#!/usr/bin/env python3
"""v2 端到端测试：流式转发、watchdog、部分/迟到回复、额度冷却、5 种执行驱动、多任务依赖、SSE。"""
import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROUTER_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(ROUTER_DIR))

import router as rt
from router import BrainRouter
from drivers import SshDriver, extract_report, render_stream_json_line


class DummyClient:
    def __init__(self, cid, label):
        self.client_id, self.browser_label, self.sent, self.closed = cid, label, [], False

    async def send_json(self, p):
        self.sent.append(p)


def mk_router(root, agents=None):
    r = BrainRouter("tok-secret", root / "bridge", ROUTER_DIR, port=0, data_dir=root / "state")
    if agents is not None:
        r.agents = agents
        r.rebuild_drivers()
    captured = []
    r.broadcast = lambda ev: captured.append(ev)
    r._captured = captured
    return r


def two_tabs(r):
    a, b = DummyClient("chrome-a", "Chrome"), DummyClient("edge-b", "Edge")
    r.clients = {"chrome-a": a, "edge-b": b}
    r._sync_client_workers(a, [{"tab_id": 1, "platform": "claude", "status": "READY"}])
    r._sync_client_workers(b, [{"tab_id": 2, "platform": "chatgpt", "status": "READY"}])
    return a, b


def ev(wid, req_id, event, **kw):
    cid, plat, _ = wid.split(":")
    d = {"worker_id": wid, "platform": plat, "request_id": req_id, "event": event}
    d.update(kw)
    return d


class StreamingAndWatchdogTests(unittest.IsolatedAsyncioTestCase):
    async def test_stream_updates_then_reply_with_thinking(self):
        with tempfile.TemporaryDirectory() as td:
            r = mk_router(Path(td))
            a, b = two_tabs(r)
            res = await r.dispatch_user_prompt("你好", auto_bridge=False)
            wid = res["worker_id"]
            self.assertEqual(wid, "chrome-a:claude:1")
            await r._handle_worker_event(a, ev(wid, res["request_id"], "busy"))
            self.assertEqual(r.pending[res["request_id"]]["state"], "acked")
            await r._handle_worker_event(a, ev(wid, res["request_id"], "stream_update", seq=1, text="", thinking="先想一想"))
            await r._handle_worker_event(a, ev(wid, res["request_id"], "stream_update", seq=2, text="你好，", thinking="先想一想……"))
            await r._handle_worker_event(a, ev(wid, res["request_id"], "stream_update", seq=1, text="旧帧", thinking=""))  # 乱序旧帧忽略
            streams = [e for e in r._captured if e.get("type") == "stream"]
            self.assertEqual(streams[-1]["answer"], "你好，")
            self.assertEqual(streams[-1]["thinking"], "先想一想……")
            await r._handle_worker_event(a, ev(wid, res["request_id"], "reply_done", text="你好，有什么可以帮你？"))
            m = r.messages[-1]
            self.assertEqual(m["role"], "assistant")
            self.assertEqual(m["meta"]["thinking"], "先想一想……")
            self.assertEqual(m["meta"]["request_id"], res["request_id"])
            self.assertEqual(r.workers[wid]["status"], "READY")
            # 富文本快照后到
            await r._handle_worker_event(a, ev(wid, res["request_id"], "reply_rich", html="<p>你好</p>"))
            self.assertEqual(r.messages[-1]["meta"]["display_html"], "<p>你好</p>")

    async def test_ack_timeout_failover_and_no_cooldown(self):
        with tempfile.TemporaryDirectory() as td:
            r = mk_router(Path(td))
            a, b = two_tabs(r)
            res = await r.dispatch_user_prompt("hi", auto_bridge=False)
            req = r.pending[res["request_id"]]
            req["dispatched_at"] -= rt.ACK_TIMEOUT_SEC + 1
            await r._watchdog_tick()
            self.assertEqual(req["worker_id"], "edge-b:chatgpt:2")
            self.assertEqual(r.workers["chrome-a:claude:1"]["status"], "READY")
            self.assertTrue(any(p.get("type") == "cancel_request" for p in a.sent))

    async def test_idle_with_partial_finalize_then_late_full_reply_dispatches(self):
        with tempfile.TemporaryDirectory() as td:
            r = mk_router(Path(td))
            a, b = two_tabs(r)
            res = await r.dispatch_user_prompt("查 docker", auto_bridge=True)
            rid, wid = res["request_id"], res["worker_id"]
            await r._handle_worker_event(a, ev(wid, rid, "stream_update", seq=1, text="我来安排执行"))
            req = r.pending[rid]
            req["last_activity"] -= rt.IDLE_TIMEOUT_SEC + 1
            await r._watchdog_tick()
            self.assertTrue(req["finalizing"])
            self.assertTrue(any(p.get("type") == "finalize_now" for p in a.sent))
            req["finalize_at"] -= rt.FINALIZE_GRACE_SEC + 1
            await r._watchdog_tick()
            self.assertNotIn(rid, r.pending)
            m = r.messages[-1]
            self.assertTrue(m["meta"].get("partial"))
            self.assertEqual(m["text"], "我来安排执行")
            # 完整回复迟到：替换部分回复并派单
            full = f'我来安排执行\n<<<HERMES_EXEC:{r.cipher}>>>\n{{"title":"查Docker","objective":"巡检","steps":[{{"id":"s1","action":"docker ps"}}]}}\n<<<END_HERMES_EXEC>>>'
            n = len(r.messages)
            await r._handle_worker_event(a, ev(wid, rid, "reply_done", text=full))
            self.assertEqual(len(r.messages), n)
            self.assertFalse(m["meta"].get("partial"))
            self.assertEqual(m["meta"]["dispatch_status"], "queued")
            self.assertEqual(len(r.store.list(states=("queued",))), 1)

    async def test_idle_without_output_fails_over(self):
        with tempfile.TemporaryDirectory() as td:
            r = mk_router(Path(td))
            a, b = two_tabs(r)
            res = await r.dispatch_user_prompt("hi", auto_bridge=False)
            await r._handle_worker_event(a, ev(res["worker_id"], res["request_id"], "busy"))
            req = r.pending[res["request_id"]]
            req["last_activity"] -= rt.IDLE_TIMEOUT_SEC + 1
            await r._watchdog_tick()
            self.assertEqual(req["worker_id"], "edge-b:chatgpt:2")

    async def test_extension_timeout_with_partial_delivers_partial(self):
        with tempfile.TemporaryDirectory() as td:
            r = mk_router(Path(td))
            a, b = two_tabs(r)
            res = await r.dispatch_user_prompt("hi", auto_bridge=False)
            await r._handle_worker_event(a, ev(res["worker_id"], res["request_id"], "stream_update", seq=1, text="一半"))
            await r._handle_worker_event(a, ev(res["worker_id"], res["request_id"], "timeout", detail="idle"))
            self.assertNotIn(res["request_id"], r.pending)
            self.assertTrue(r.messages[-1]["meta"]["partial"])
            self.assertEqual(r.workers[res["worker_id"]]["status"], "READY")

    async def test_quota_cooldown_uses_page_hint(self):
        with tempfile.TemporaryDirectory() as td:
            r = mk_router(Path(td))
            a, b = two_tabs(r)
            res = await r.dispatch_user_prompt("hi", auto_bridge=False)
            await r._handle_worker_event(a, ev(res["worker_id"], res["request_id"], "quota_exhausted", cooldown_sec=1800))
            w = r.workers["chrome-a:claude:1"]
            self.assertEqual(w["status"], "COOLDOWN")
            self.assertAlmostEqual(w["cooldown_until"] - time.time(), 1800, delta=5)
            self.assertEqual(r.pending[res["request_id"]]["worker_id"], "edge-b:chatgpt:2")

    async def test_orphaned_worker_fails_over_after_grace(self):
        with tempfile.TemporaryDirectory() as td:
            r = mk_router(Path(td))
            a, b = two_tabs(r)
            res = await r.dispatch_user_prompt("hi", auto_bridge=False)
            req = r.pending[res["request_id"]]
            del r.workers["chrome-a:claude:1"]
            await r._watchdog_tick()
            self.assertEqual(req["worker_id"], "chrome-a:claude:1")
            req["orphan_since"] -= rt.ORPHAN_GRACE_SEC + 1
            await r._watchdog_tick()
            self.assertEqual(req["worker_id"], "edge-b:chatgpt:2")


class MultiAgentTests(unittest.IsolatedAsyncioTestCase):
    async def test_multi_envelope_agent_routing_and_depends_on(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fa = root / "fileagent"
            agents = [
                {"id": "hermes-default", "name": "Hermes", "type": "watchpaths", "target": str(root / "bridge"), "is_default": True, "enabled": True},
                {"id": "coder", "name": "Coder", "type": "file", "target": str(fa), "enabled": True},
            ]
            (root / "bridge" / "tasks" / "01_queued").mkdir(parents=True)
            r = mk_router(root, agents)
            a, b = two_tabs(r)
            res = await r.dispatch_user_prompt("先巡检再改代码", auto_bridge=True)
            self.assertIn("`coder`", r.pending[res["request_id"]]["prompt"])
            txt = (f'分两步\n<<<HERMES_EXEC:{r.cipher}>>>\n{{"title":"巡检","objective":"x","agent":"hermes-default","steps":[{{"id":"s1","action":"a"}}]}}\n<<<END_HERMES_EXEC>>>\n'
                   f'<<<HERMES_EXEC:{r.cipher}>>>\n{{"title":"改代码","objective":"y","agent":"coder","depends_on":["巡检"],"steps":[{{"id":"s1","action":"b"}}]}}\n<<<END_HERMES_EXEC>>>')
            await r._handle_worker_event(a, ev(res["worker_id"], res["request_id"], "reply_done", text=txt))
            meta = r.messages[-1]["meta"]
            self.assertEqual(len(meta["tasks"]), 2)
            t1, t2 = meta["tasks"]
            self.assertTrue(t1["task_id"].startswith("G-"))
            self.assertTrue(t2["task_id"].startswith("W-"))
            await r._scheduler_tick()
            self.assertEqual(r.store.get(t1["task_id"])["state"], "dispatched")
            self.assertEqual(r.store.get(t2["task_id"])["state"], "queued")  # 等依赖
            self.assertFalse(any((fa / "inbox").glob("*.json")))
            # Hermes 汇报 -> t1 done -> t2 投递到 file 信箱
            (root / "bridge" / "reports").mkdir(exist_ok=True)
            (root / "bridge" / "reports" / f"R-{t1['task_id']}.json").write_text(json.dumps({"task_id": t1["task_id"], "status": "success", "summary": "ok"}))
            await r._scheduler_tick()
            await r._scheduler_tick()
            self.assertEqual(r.store.get(t1["task_id"])["state"], "done")
            self.assertTrue((fa / "inbox" / f"{t2['task_id']}.json").exists())
            # file 驱动：认领 + 日志 + 汇报
            (fa / "inbox" / f"{t2['task_id']}.json").replace(fa / "claimed" / f"{t2['task_id']}.json")
            (fa / "logs" / f"{t2['task_id']}.log").write_text("step1 ok\nstep2 ok\n")
            await r._scheduler_tick()
            self.assertEqual(r.store.get(t2["task_id"])["state"], "running")
            lines = [l["line"] for l in r.store.logs(t2["task_id"])]
            self.assertIn("step2 ok", lines)
            (fa / "outbox" / f"R-{t2['task_id']}.json").write_text(json.dumps({"task_id": t2["task_id"], "status": "success", "summary": "改好了"}))
            await r._scheduler_tick()
            self.assertEqual(r.store.get(t2["task_id"])["state"], "done")

    async def test_failed_dependency_skips_child(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agents = [{"id": "c", "name": "C", "type": "file", "target": str(root / "fa"), "is_default": True, "enabled": True}]
            r = mk_router(root, agents)
            t1 = r._create_task({"title": "a", "objective": "a", "steps": [{"id": "s1"}]}, agents[0])
            t2 = r._create_task({"title": "b", "objective": "b", "steps": [{"id": "s1"}]}, agents[0])
            obj = r.store.get(t2["task_id"])["task"]; obj["depends_on"] = [t1["task_id"]]
            r.store.update(t2["task_id"], task_obj=obj, state="queued")
            r.on_agent_failed(t1["task_id"], "boom")
            await r._scheduler_tick()
            self.assertEqual(r.store.get(t2["task_id"])["state"], "failed")

    async def test_cli_driver_runs_command_streams_logs_and_reviews(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script = root / "fake_agent.sh"
            script.write_text('#!/bin/bash\nread -r -d "" P\necho "收到任务 $(echo "$P" | grep -c 任务单)"\necho "working..."\n'
                              'echo \'<<<WBR_REPORT>>>\'\necho \'{"status":"success","summary":"done by cli","step_results":[{"id":"s1","action":"ls","result":"a b","exit_code":0}]}\'\n'
                              'echo \'<<<END_WBR_REPORT>>>\'\n')
            script.chmod(0o755)
            agents = [{"id": "cli1", "name": "CLI", "type": "cli", "command": str(script), "is_default": True, "enabled": True}]
            r = mk_router(root, agents)
            t = r._create_task({"title": "列目录", "objective": "ls", "steps": [{"id": "s1", "action": "ls"}]}, agents[0])
            await r._scheduler_tick()
            for _ in range(50):
                await asyncio.sleep(0.1)
                if r.store.get(t["task_id"])["state"] == "done":
                    break
            row = r.store.get(t["task_id"])
            self.assertEqual(row["state"], "done")
            self.assertEqual(row["report"]["summary"], "done by cli")
            lines = [l["line"] for l in r.store.logs(t["task_id"])]
            self.assertIn("working...", lines)
            await asyncio.sleep(0.1)
            # 没有网页 AI 在线 -> 审阅降级为本地模板卡片
            self.assertTrue(any(m["role"] == "bridge" and m["meta"].get("task_id") == t["task_id"] for m in r.messages))

    async def test_cli_driver_synthesizes_report_on_crash(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agents = [{"id": "cli1", "name": "CLI", "type": "cli", "command": "echo oops; exit 3", "is_default": True, "enabled": True}]
            r = mk_router(root, agents)
            t = r._create_task({"title": "x", "objective": "x", "steps": [{"id": "s1"}]}, agents[0])
            await r._scheduler_tick()
            for _ in range(30):
                await asyncio.sleep(0.1)
                if r.store.get(t["task_id"])["state"] in ("done", "failed"):
                    break
            row = r.store.get(t["task_id"])
            self.assertEqual(row["state"], "failed")
            self.assertTrue(row["report"].get("synthesized"))

    def test_ssh_command_building(self):
        d = SshDriver({"id": "s", "type": "ssh", "host": "hermes-mac", "command": 'hermes -z "$(cat)"'}, None)
        cmd, stdin = d._build({"task_id": "W-1"}, "PROMPT", "/tmp/x")
        self.assertIn("hermes-mac", cmd)
        self.assertIn("BatchMode=yes", cmd)
        self.assertEqual(stdin, "PROMPT")

    def test_report_extraction_and_stream_json(self):
        rep = extract_report('blah\n<<<WBR_REPORT>>>\n```json\n{"status":"success","summary":"x",}\n```\n<<<END_WBR_REPORT>>>')
        self.assertEqual(rep["status"], "success")
        disp, frag, fin = render_stream_json_line(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "hi"}, {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}]}}))
        self.assertIn("🔧 Bash: ls", disp)
        self.assertEqual(frag, "hi")
        _, _, fin = render_stream_json_line(json.dumps({"type": "result", "result": "final"}))
        self.assertEqual(fin, "final")

    async def test_ws_driver_end_to_end_with_wbr_agent(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            r = BrainRouter("tok-secret", None, ROUTER_DIR, port=0, data_dir=root / "state")
            srv = await asyncio.start_server(r.handle_conn, "127.0.0.1", 0)
            port = srv.sockets[0].getsockname()[1]
            r.port = port
            sched = asyncio.create_task(r.scheduler())
            agent_py = ROUTER_DIR.parent / "agent" / "wbr_agent.py"
            cmd = "cat >/dev/null; echo step-a; echo '<<<WBR_REPORT>>>'; echo '{\"status\":\"success\",\"summary\":\"ws ok\"}'; echo '<<<END_WBR_REPORT>>>'"
            proc = await asyncio.create_subprocess_exec(sys.executable, str(agent_py), "--router", f"ws://127.0.0.1:{port}/agent",
                                                        "--token", "tok-secret", "--agent-id", "remote1", "--name", "Remote One",
                                                        "--command", cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            try:
                for _ in range(50):
                    await asyncio.sleep(0.1)
                    if r.drivers.get("remote1") and r.drivers["remote1"].online():
                        break
                self.assertTrue(r.drivers["remote1"].online())
                agent = next(a for a in r.agents if a["id"] == "remote1")
                self.assertEqual(agent["type"], "ws")
                t = r._create_task({"title": "远端", "objective": "x", "steps": [{"id": "s1"}]}, agent)
                for _ in range(80):
                    await asyncio.sleep(0.1)
                    if r.store.get(t["task_id"])["state"] == "done":
                        break
                row = r.store.get(t["task_id"])
                self.assertEqual(row["state"], "done")
                self.assertEqual(row["report"]["summary"], "ws ok")
                self.assertIn("step-a", [l["line"] for l in r.store.logs(t["task_id"])])
            finally:
                proc.kill()
                await proc.wait()
                sched.cancel()
                srv.close()

    async def test_sse_endpoint_pushes_events(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            r = BrainRouter("tok-secret", None, ROUTER_DIR, port=0, data_dir=root / "state")
            srv = await asyncio.start_server(r.handle_conn, "127.0.0.1", 0)
            port = srv.sockets[0].getsockname()[1]
            try:
                rd, wr = await asyncio.open_connection("127.0.0.1", port)
                wr.write(b"GET /api/events?token=bad HTTP/1.1\r\nHost: x\r\n\r\n"); await wr.drain()
                self.assertIn(b"401", await rd.readline())
                wr.close()
                rd, wr = await asyncio.open_connection("127.0.0.1", port)
                wr.write(b"GET /api/events?token=tok-secret HTTP/1.1\r\nHost: x\r\n\r\n"); await wr.drain()
                self.assertIn(b"200", await rd.readline())
                await asyncio.sleep(0.1)
                r.add_chat("system", "hello")
                buf = b""
                for _ in range(20):
                    buf += await asyncio.wait_for(rd.read(4096), timeout=2)
                    if b"state_changed" in buf:
                        break
                self.assertIn(b"state_changed", buf)
                wr.close()
            finally:
                srv.close()

    async def test_watchpaths_imports_history_and_external_reports(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            br = root / "bridge"
            for st in ("01_queued", "02_running", "03_awaiting_approval", "04_done", "05_failed"):
                (br / "tasks" / st).mkdir(parents=True)
            (br / "reports").mkdir()
            (br / "tasks" / "04_done" / "G-1-old.json").write_text(json.dumps({"task_id": "G-1-old", "title": "旧任务", "created_at": "2026-11-25T10:00:00+0800"}))
            (br / "reports" / "R-G-1-old.json").write_text(json.dumps({"task_id": "G-1-old", "status": "success", "summary": "old"}))
            agents = [{"id": "hermes-default", "name": "Hermes", "type": "watchpaths", "target": str(br), "is_default": True, "enabled": True}]
            r = mk_router(root, agents)
            await r._scheduler_tick()
            self.assertEqual(r.store.get("G-1-old")["state"], "done")
            self.assertFalse(any(m["role"] == "bridge" for m in r.messages))  # 历史汇报不重复审阅
            # Gemini App 等外部来源下发、Hermes 回写的新汇报
            (br / "tasks" / "04_done" / "G-2-ext.json").write_text(json.dumps({"task_id": "G-2-ext", "title": "外部任务"}))
            (br / "reports" / "R-G-2-ext.json").write_text(json.dumps({"task_id": "G-2-ext", "status": "success", "summary": "ext"}))
            await r._scheduler_tick()
            await asyncio.sleep(0.05)
            self.assertEqual(r.store.get("G-2-ext")["state"], "done")
            self.assertTrue(any(m["role"] == "bridge" and m["meta"].get("task_id") == "G-2-ext" for m in r.messages))

    async def test_high_risk_waits_for_approval_then_dispatches(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agents = [{"id": "c", "name": "C", "type": "file", "target": str(root / "fa"), "is_default": True, "enabled": True}]
            r = mk_router(root, agents)
            t = r._create_task({"title": "危险", "objective": "rm", "risk_level": "high", "steps": [{"id": "s1"}]}, agents[0])
            await r._scheduler_tick()
            self.assertEqual(r.store.get(t["task_id"])["state"], "awaiting_approval")
            self.assertEqual(len(r._build_state_payload()["approvals"]), 1)
            ok, _ = r.decide(t["task_id"], True)
            self.assertTrue(ok)
            await r._scheduler_tick()
            self.assertEqual(r.store.get(t["task_id"])["state"], "dispatched")


if __name__ == "__main__":
    unittest.main()
