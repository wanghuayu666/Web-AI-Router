#!/usr/bin/env python3
"""wbr_agent.py —— Web AI Router 的远端执行端（ws 驱动），单文件、只用标准库（Python 3.8+）。

在任意一台机器上运行，它会主动连上 Router 的 /agent 通道，领取任务后在本机拉起你指定的命令行 Agent
（Hermes / Claude Code / Codex / OpenCode …）执行，实时回传日志并交回结构化汇报。断线自动重连，带租约心跳。

用法示例：
  python3 wbr_agent.py --router ws://127.0.0.1:18865/agent --token <Router token> \
      --agent-id hermes-local --name "Hermes" \
      --command 'hermes -z "$(cat)"'

  # Claude Code
  python3 wbr_agent.py --router ws://127.0.0.1:18865/agent --token ... --agent-id claude-local \
      --command 'claude -p --output-format stream-json --verbose --permission-mode acceptEdits' --cwd ~/code

命令模板里 prompt 默认经 stdin 传入；也可用占位符 {prompt_file} {prompt} {task_id}。
注意：Router 默认只监听 127.0.0.1，跨机器连接需要用 SSH 隧道（ssh -N -L 18865:127.0.0.1:18865 user@remote-host）。
"""
import argparse
import asyncio
import base64
import json
import os
import platform
import re
import secrets
import shlex
import socket
import struct
import sys
import tempfile
import time
import urllib.parse

REPORT_BEGIN, REPORT_END = "<<<WBR_REPORT>>>", "<<<END_WBR_REPORT>>>"


# ----------------------------------------------------------------- 最小 WebSocket 客户端
class WS:
    def __init__(self, reader, writer):
        self.r, self.w = reader, writer
        self.lock = asyncio.Lock()
        self.closed = False

    @classmethod
    async def connect(cls, url):
        u = urllib.parse.urlparse(url)
        port = u.port or (443 if u.scheme == "wss" else 80)
        if u.scheme == "wss":
            import ssl
            reader, writer = await asyncio.open_connection(u.hostname, port, ssl=ssl.create_default_context(), limit=32 * 1024 * 1024)
        else:
            reader, writer = await asyncio.open_connection(u.hostname, port, limit=32 * 1024 * 1024)
        key = base64.b64encode(secrets.token_bytes(16)).decode()
        path = u.path + (("?" + u.query) if u.query else "")
        writer.write((f"GET {path} HTTP/1.1\r\nHost: {u.hostname}:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        await writer.drain()
        status = await reader.readline()
        if b"101" not in status:
            raise ConnectionError(f"handshake failed: {status!r}")
        while (await reader.readline()) not in (b"\r\n", b""):
            pass
        return cls(reader, writer)

    async def send_json(self, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        mask = secrets.token_bytes(4)
        n = len(data)
        hdr = bytearray([0x81])
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126); hdr += struct.pack("!H", n)
        else:
            hdr.append(0x80 | 127); hdr += struct.pack("!Q", n)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        async with self.lock:
            self.w.write(bytes(hdr) + mask + masked)
            await self.w.drain()

    async def recv_json(self):
        chunks = []
        while True:
            h = await self.r.readexactly(2)
            fin, op, n = h[0] & 0x80, h[0] & 0x0F, h[1] & 0x7F
            if n == 126:
                n = struct.unpack("!H", await self.r.readexactly(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", await self.r.readexactly(8))[0]
            if h[1] & 0x80:
                m = await self.r.readexactly(4)
                payload = bytes(b ^ m[i % 4] for i, b in enumerate(await self.r.readexactly(n)))
            else:
                payload = await self.r.readexactly(n)
            if op == 0x8:
                raise ConnectionError("closed by router")
            if op == 0x9:
                continue
            if op in (0x1, 0x0, 0x2):
                chunks.append(payload)
                if fin:
                    return json.loads(b"".join(chunks).decode("utf-8"))

    def close(self):
        self.closed = True
        try:
            self.w.close()
        except Exception:
            pass


# ----------------------------------------------------------------- 执行
def extract_report(text):
    idx = (text or "").rfind(REPORT_BEGIN)
    if idx == -1:
        return None
    end = text.find(REPORT_END, idx)
    body = text[idx + len(REPORT_BEGIN): end if end != -1 else len(text)].strip()
    body = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", body)
    body = re.sub(r"\s*```$", "", body)
    lb, rb = body.find("{"), body.rfind("}")
    if lb != -1 and rb != -1:
        body = body[lb:rb + 1]
    body = re.sub(r",\s*([}\]])", r"\1", body)
    try:
        o = json.loads(body, strict=False)
        return o if isinstance(o, dict) else None
    except Exception:
        return None


def readable(line):
    """把 stream-json / codex --json 行翻译成 (显示行, 正文片段, 最终结果)。"""
    try:
        o = json.loads(line)
    except Exception:
        return line, line, None
    if not isinstance(o, dict):
        return line, line, None
    t = o.get("type", "")
    if t == "assistant" and isinstance(o.get("message"), dict):
        disp, frag = [], []
        for c in o["message"].get("content") or []:
            if isinstance(c, dict) and c.get("type") == "text":
                disp.append(c.get("text", "")); frag.append(c.get("text", ""))
            elif isinstance(c, dict) and c.get("type") == "tool_use":
                inp = c.get("input") or {}
                disp.append(f"🔧 {c.get('name')}: {inp.get('command') or inp.get('file_path') or json.dumps(inp, ensure_ascii=False)[:200]}")
        return "\n".join(disp) or None, "\n".join(frag) or None, None
    if t == "result":
        return "✔ 结束", None, o.get("result") if isinstance(o.get("result"), str) else None
    if t.startswith("item."):
        it = o.get("item") or {}
        if it.get("type") in ("agent_message", "assistant_message"):
            return it.get("text"), it.get("text"), None
        if it.get("type") == "command_execution":
            return f"$ {it.get('command', '')}", None, None
        return None, None, None
    return line, None, None


class Agent:
    def __init__(self, a):
        self.a = a
        self.ws = None
        self.running = {}   # task_id -> proc

    async def run_task(self, task, prompt):
        tid = task.get("task_id")
        await self.send({"type": "task_claimed", "task_id": tid})
        fd, pf = tempfile.mkstemp(prefix=f"wbr-{tid}-", suffix=".md")
        os.write(fd, prompt.encode("utf-8")); os.close(fd)
        tpl = self.a.command
        uses = any(k in tpl for k in ("{prompt}", "{prompt_file}"))
        cmd = tpl.replace("{prompt_file}", shlex.quote(pf)).replace("{task_id}", shlex.quote(tid or "")).replace("{prompt}", shlex.quote(prompt))
        await self.log(tid, f"▶ {platform.node()}: {cmd[:300]}", "system")
        text, tail, final = [], [], None
        rc = -1
        try:
            proc = await asyncio.create_subprocess_shell(
                cmd, executable="/bin/bash", stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT, cwd=os.path.expanduser(self.a.cwd) if self.a.cwd else None, limit=8 * 1024 * 1024)
            self.running[tid] = proc
            if not uses:
                proc.stdin.write(prompt.encode("utf-8"))
                await proc.stdin.drain()
            proc.stdin.close()

            async def pump():
                nonlocal final
                while True:
                    b = await proc.stdout.readline()
                    if not b:
                        break
                    ln = b.decode("utf-8", errors="replace").rstrip("\n")
                    tail.append(ln)
                    del tail[:-400]
                    disp, frag, fin = readable(ln)
                    if frag:
                        text.append(frag)
                    if fin:
                        final = fin
                    if disp:
                        await self.log(tid, disp)
            try:
                await asyncio.wait_for(pump(), timeout=self.a.timeout)
            except asyncio.TimeoutError:
                proc.kill()
                await self.log(tid, f"⚠ 超时 {self.a.timeout}s，已终止", "system")
            rc = await proc.wait()
            full = (final or "") + "\n" + "\n".join(text)
            rep = extract_report(full) or extract_report("\n".join(tail))
            if rep is None:
                ok = rc == 0
                rep = {"task_id": tid, "status": "success" if ok else "failed",
                       "summary": "执行端已退出（未输出结构化汇报），以下为输出尾部" if ok else f"执行端异常退出（exit {rc}）",
                       "step_results": [{"id": "raw", "action": "原始输出（尾部）", "result": "\n".join(tail)[-6000:], "exit_code": rc, "ok": ok}],
                       "synthesized": True}
            rep.setdefault("task_id", tid)
            rep.setdefault("finished_at", time.strftime("%Y-%m-%dT%H:%M:%S%z"))
            rep.setdefault("from", self.a.agent_id)
            await self.send({"type": "task_report", "task_id": tid, "report": rep})
        except Exception as e:
            await self.send({"type": "task_failed", "task_id": tid, "error": f"{type(e).__name__}: {e}"})
        finally:
            self.running.pop(tid, None)
            try:
                os.unlink(pf)
            except Exception:
                pass

    async def send(self, obj):
        for _ in range(60):
            try:
                if self.ws and not self.ws.closed:
                    await self.ws.send_json(obj)
                    return
            except Exception:
                pass
            await asyncio.sleep(2)   # 断线期间等重连后再发，汇报不丢

    async def log(self, tid, line, stream="stdout"):
        await self.send({"type": "task_log", "task_id": tid, "line": line, "stream": stream})

    async def heartbeat(self):
        while True:
            await asyncio.sleep(25)
            try:
                if self.ws and not self.ws.closed:
                    await self.ws.send_json({"type": "heartbeat", "running": list(self.running)})
            except Exception:
                pass

    async def main(self):
        asyncio.ensure_future(self.heartbeat())
        backoff = 1
        sep = "&" if "?" in self.a.router else "?"
        url = f"{self.a.router}{sep}token={urllib.parse.quote(self.a.token)}&agent_id={urllib.parse.quote(self.a.agent_id)}"
        while True:
            try:
                self.ws = await WS.connect(url)
                await self.ws.send_json({"type": "hello", "name": self.a.name or self.a.agent_id, "role": self.a.role,
                                         "hostname": platform.node(), "platform": platform.platform(),
                                         "capabilities": [c.strip() for c in (self.a.capabilities or "").split(",") if c.strip()],
                                         "notes": self.a.notes, "concurrency": self.a.concurrency, "running": list(self.running)})
                print(f"[wbr_agent] connected as {self.a.agent_id}", flush=True)
                backoff = 1
                while True:
                    msg = await self.ws.recv_json()
                    t = msg.get("type")
                    if t == "task_assign":
                        task = msg.get("task") or {}
                        print(f"[wbr_agent] task {task.get('task_id')}: {task.get('title')}", flush=True)
                        asyncio.ensure_future(self.run_task(task, msg.get("executor_prompt") or json.dumps(task, ensure_ascii=False)))
                    elif t == "task_cancel":
                        p = self.running.get(msg.get("task_id"))
                        if p:
                            p.kill()
                    elif t == "error":
                        print(f"[wbr_agent] router error: {msg.get('error')}", flush=True)
            except Exception as e:
                print(f"[wbr_agent] disconnected: {type(e).__name__}: {e}; retry in {backoff}s", flush=True)
            if self.ws:
                self.ws.close()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30)


def main():
    p = argparse.ArgumentParser(description="Web AI Router 远端执行端（ws 驱动）")
    p.add_argument("--router", default=os.environ.get("WBR_ROUTER", "ws://127.0.0.1:18865/agent"))
    p.add_argument("--token", default=os.environ.get("WBR_TOKEN", ""))
    p.add_argument("--agent-id", default=os.environ.get("WBR_AGENT_ID", socket.gethostname().split(".")[0].lower()))
    p.add_argument("--name", default="")
    p.add_argument("--role", default="远端执行 Agent")
    p.add_argument("--command", required=True, help="执行命令模板，prompt 默认经 stdin 传入")
    p.add_argument("--cwd", default="")
    p.add_argument("--timeout", type=int, default=3600)
    p.add_argument("--concurrency", type=int, default=1)
    p.add_argument("--capabilities", default="shell")
    p.add_argument("--notes", default="")
    a = p.parse_args()
    if not a.token:
        sys.exit("需要 --token（Router 数据目录下的 token 文件内容）")
    try:
        asyncio.run(Agent(a).main())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
