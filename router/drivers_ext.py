#!/usr/bin/env python3
"""Web AI Router 扩展执行驱动（Python 3.9+ 兼容，仅使用标准库）：

  dsh         DeepSeek Harness 本地 Agent：经 ACP（Agent Client Protocol v1，stdio JSON-RPC）
              拉起 `dsh --profile <profile>`，每张任务单一个持久会话（与 DSH.app 共用 ~/.dsh 会话库）。
  hermes-api  Hermes Agent API Server：POST /api/sessions 建会话，
              POST /api/sessions/{id}/chat/stream 流式执行（SSE），/v1/runs/{run}/approval 审批，/v1/runs/{run}/stop 中止。
              支持两种鉴权方式：手填 base_url + api_key（远程 Hermes）；或 api_key_source=local 读取本机 ~/.hermes/.env。
"""
import asyncio
import json
import os
import time
import threading
import urllib.request
import urllib.error
from pathlib import Path

from drivers import BaseDriver, build_executor_prompt, extract_report, synth_report

DSH_APP = "/Applications/DeepSeek Harness.app"
DSH_BIN = DSH_APP + "/Contents/Resources/runtime/cli/bin/dsh"


# ---------------------------------------------------------------------------
# ACP stdio 客户端
# ---------------------------------------------------------------------------
class AcpClient:
    """一个 `dsh --profile <p>` 进程 = 一条 ACP 连接，可并行多个会话。"""

    def __init__(self, argv, cwd=None, env=None, on_stderr=None):
        self.argv, self.cwd, self.env, self.on_stderr = argv, cwd, env, on_stderr
        self.proc = None
        self._id = 0
        self._pending = {}
        self.session_handlers = {}        # sessionId -> callable(update dict)
        self.permission_handler = None    # async callable(params) -> optionId
        self.init_result = None
        self._lock = asyncio.Lock()

    @property
    def alive(self):
        return self.proc is not None and self.proc.returncode is None

    async def ensure(self):
        async with self._lock:
            if self.alive:
                return
            self.proc = await asyncio.create_subprocess_exec(
                *self.argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, cwd=self.cwd, env=self.env, limit=1 << 25)
            self._pending = {}
            asyncio.ensure_future(self._read_stdout(self.proc))
            asyncio.ensure_future(self._read_stderr(self.proc))
            self.init_result = await self.call("initialize", {
                "protocolVersion": 1,
                "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
            }, timeout=120)

    def _write(self, obj):
        if not self.alive:
            raise RuntimeError("dsh ACP 进程未运行")
        self.proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))

    async def call(self, method, params, timeout=None):
        self._id += 1
        rid = self._id
        fut = asyncio.get_event_loop().create_future()
        self._pending[rid] = fut
        self._write({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        await self.proc.stdin.drain()
        msg = await (asyncio.wait_for(fut, timeout) if timeout else fut)
        if "error" in msg:
            err = msg["error"] or {}
            detail = (err.get("data") or {}).get("details") if isinstance(err.get("data"), dict) else None
            raise RuntimeError(f"ACP {method} 失败：{err.get('message')}" + (f"（{detail}）" if detail else ""))
        return msg.get("result") or {}

    async def close(self):
        """关闭 ACP 进程：先关 stdin 让它自己退，5 秒不退再 kill。"""
        proc, self.proc = self.proc, None
        if proc is None:
            return
        try:
            if proc.stdin and not proc.stdin.is_closing():
                proc.stdin.close()
        except Exception:
            pass
        try:
            await asyncio.wait_for(proc.wait(), 5)
        except Exception:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass

    async def notify(self, method, params):
        self._write({"jsonrpc": "2.0", "method": method, "params": params})
        await self.proc.stdin.drain()

    async def _read_stdout(self, proc):
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            try:
                msg = json.loads(line)
            except Exception:
                continue
            if "method" in msg and "id" in msg:
                asyncio.ensure_future(self._on_request(msg))
            elif "method" in msg:
                if msg["method"] == "session/update":
                    p = msg.get("params") or {}
                    h = self.session_handlers.get(p.get("sessionId"))
                    if h:
                        try:
                            h(p.get("update") or {})
                        except Exception:
                            pass
            else:
                fut = self._pending.pop(msg.get("id"), None)
                if fut and not fut.done():
                    fut.set_result(msg)
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_result({"error": {"message": "dsh ACP 进程已退出"}})
        self._pending = {}

    async def _read_stderr(self, proc):
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            if self.on_stderr:
                try:
                    self.on_stderr(line.decode("utf-8", "replace").rstrip())
                except Exception:
                    pass

    async def _on_request(self, msg):
        method, rid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
        try:
            if method == "session/request_permission":
                option_id = None
                if self.permission_handler:
                    option_id = await self.permission_handler(params)
                if option_id is None:
                    self._write({"jsonrpc": "2.0", "id": rid, "result": {"outcome": {"outcome": "cancelled"}}})
                else:
                    self._write({"jsonrpc": "2.0", "id": rid, "result": {"outcome": {"outcome": "selected", "optionId": option_id}}})
            else:
                self._write({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"client does not support {method}"}})
            await self.proc.stdin.drain()
        except Exception:
            pass



def _content_text(c):
    if isinstance(c, dict):
        if c.get("type") == "text":
            return c.get("text") or ""
        if "content" in c:
            return _content_text(c["content"])
    if isinstance(c, list):
        return "".join(_content_text(x) for x in c)
    return ""


# ---------------------------------------------------------------------------
# dsh：DeepSeek Harness（ACP）
# ---------------------------------------------------------------------------
class DshAcpDriver(BaseDriver):
    """agent 配置：
      profile       dsh profile（默认 wbr；带 chrome-use / computer-use / 搜索插件）
      cwd / target  任务默认工作目录（绝对路径，默认本仓库 workspace/）
      model         可选，形如 provider/model-name，会话级覆盖
      reasoning     可选 off / low / high / max
      approval      auto（默认，自动允许一次）/ deny
      timeout_sec   单任务最长秒数（默认 3600）
      concurrency   并行任务数（默认 2，同一 ACP 进程多会话）
      dsh_bin       可选，自定义 dsh 启动器路径
    """
    kind = "dsh"
    default_concurrency = 2

    def __init__(self, agent, router):
        super().__init__(agent, router)
        self.running = {}     # task_id -> sessionId
        self.client = None
        self.last_error = ""

    def _bin(self):
        return self.agent.get("dsh_bin") or DSH_BIN

    def online(self):
        try:
            return Path(self._bin()).exists()
        except OSError:
            return False

    def status_text(self):
        if not self.online():
            return "未找到 DeepSeek Harness.app"
        if self.running:
            return f"执行中 {len(self.running)} 项"
        if self.last_error:
            return "待命（上次错误：" + self.last_error[:60] + "）"
        return "在线待命（ACP）"

    def _timeout(self):
        try:
            return int(self.agent.get("timeout_sec") or 3600)
        except Exception:
            return 3600

    def _default_cwd(self):
        c = self.agent.get("cwd") or self.agent.get("target")
        if c:
            return str(Path(c).expanduser())
        return str(Path(__file__).resolve().parent.parent / "workspace")

    def _client(self):
        if self.client is None:
            env = dict(os.environ)
            env.setdefault("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
            self.client = AcpClient([self._bin(), "--profile", self.agent.get("profile") or "wbr"],
                                    cwd=str(Path.home()), env=env,
                                    on_stderr=lambda ln: self._stderr(ln))
            self.client.permission_handler = self._permission
        return self.client

    def _stderr(self, line):
        if line.strip():
            self.last_error = line.strip()
            for tid in list(self.running):
                self.router.on_agent_log(tid, "dsh: " + line[:500], "stderr")

    async def _permission(self, params):
        opts = params.get("options") or []
        tc = params.get("toolCall") or {}
        sid = params.get("sessionId")
        tid = next((t for t, s in self.running.items() if s == sid), None)
        title = tc.get("title") or tc.get("kind") or "工具调用"
        policy = (self.agent.get("approval") or "auto").lower()
        pick = None
        if policy != "deny":
            for kind in ("allow_once", "allow_always"):
                pick = next((o.get("optionId") for o in opts if o.get("kind") == kind), None)
                if pick:
                    break
        else:
            pick = next((o.get("optionId") for o in opts if str(o.get("kind", "")).startswith("reject")), None)
        if tid:
            self.router.on_agent_log(tid, f"🔐 权限请求：{title} → {'允许一次' if policy != 'deny' else '拒绝'}", "system")
        return pick

    async def dispatch(self, task_obj):
        if not self.online():
            raise RuntimeError("未找到 DeepSeek Harness.app（" + self._bin() + "）")
        tid = task_obj["task_id"]
        self.running[tid] = None
        asyncio.ensure_future(self._run(task_obj))

    async def _run(self, task_obj):
        tid = task_obj["task_id"]
        msg_parts, thought_parts = [], []
        tools = {}
        sid = None
        client = self._client()
        try:
            await client.ensure()
            cwd = task_obj.get("workdir") or task_obj.get("cwd") or self._default_cwd()
            cwd = str(Path(cwd).expanduser())
            Path(cwd).mkdir(parents=True, exist_ok=True)
            res = await client.call("session/new", {"cwd": cwd, "mcpServers": []}, timeout=120)
            sid = res.get("sessionId")
            if not sid:
                raise RuntimeError("ACP session/new 未返回 sessionId")
            self.running[tid] = sid
            await self._apply_options(client, sid, res.get("configOptions") or [], tid)

            last_flush = [0.0]
            buf = {"thought": "", "msg": ""}

            def flush(kind):
                text = buf[kind]
                if text.strip():
                    self.router.on_agent_log(tid, ("💭 " if kind == "thought" else "") + text.strip()[-2000:], "thinking" if kind == "thought" else "stdout")
                buf[kind] = ""

            def on_update(u):
                k = u.get("sessionUpdate")
                if k == "agent_message_chunk":
                    t = _content_text(u.get("content"))
                    msg_parts.append(t); buf["msg"] += t
                    if "\n" in buf["msg"] or len(buf["msg"]) > 400:
                        flush("msg")
                elif k == "agent_thought_chunk":
                    t = _content_text(u.get("content"))
                    thought_parts.append(t); buf["thought"] += t
                    if len(buf["thought"]) > 600 or "\n\n" in buf["thought"]:
                        flush("thought")
                elif k in ("tool_call", "tool_call_update"):
                    if buf["thought"]:
                        flush("thought")
                    tc_id = u.get("toolCallId") or str(len(tools))
                    cur = tools.setdefault(tc_id, {})
                    if u.get("title"):
                        cur["title"] = u.get("title")
                    if u.get("kind"):
                        cur["kind"] = u.get("kind")
                    st = u.get("status")
                    title = cur.get("title") or cur.get("kind") or "tool"
                    if k == "tool_call":
                        self.router.on_agent_log(tid, f"🔧 {title}", "tool")
                    elif st in ("completed", "failed"):
                        out = _content_text(u.get("content"))[:800]
                        self.router.on_agent_log(tid, f"{'✅' if st == 'completed' else '❌'} {title}" + (f"\n{out}" if out else ""), "tool")
                elif k == "plan":
                    entries = u.get("entries") or []
                    if entries:
                        self.router.on_agent_log(tid, "📋 计划：\n" + "\n".join(f"- [{e.get('status','')}] {e.get('content','')}" for e in entries), "system")

            client.session_handlers[sid] = on_update
            self.router.on_agent_started(tid)
            self.router.on_agent_log(tid, f"▶ DeepSeek Harness（ACP · profile {self.agent.get('profile') or 'wbr'}）会话 {sid}，工作目录 {cwd}", "system")
            prompt = build_executor_prompt(task_obj, self.agent)
            try:
                r = await client.call("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": prompt}]},
                                      timeout=self._timeout())
                stop = r.get("stopReason") or "end_turn"
                timed_out = False
            except asyncio.TimeoutError:
                await client.notify("session/cancel", {"sessionId": sid})
                stop, timed_out = "timeout", True
            flush("thought"); flush("msg")
            text = "".join(msg_parts)
            report = extract_report(text)
            if report is None:
                ok = stop == "end_turn"
                reason = ""
                if timed_out:
                    reason = f"执行超时（>{self._timeout()} 秒）已取消"
                elif stop == "cancelled":
                    reason = "任务已取消"
                elif stop not in ("end_turn",):
                    reason = f"DSH 结束原因：{stop}"
                report = synth_report(task_obj, 0 if ok else 1, text[-8000:] or "(DSH 没有输出文字)", reason=reason)
                if ok and text.strip():
                    report["status"] = "success"
                    report["summary"] = text.strip()[:600]
            report.setdefault("task_id", tid)
            report.setdefault("dsh_session_id", sid)
            self.router.on_agent_report(tid, report, {"artifacts_dir": None})
        except Exception as e:
            self.router.on_agent_failed(tid, f"DeepSeek Harness：{type(e).__name__}: {e}")
        finally:
            if sid:
                client.session_handlers.pop(sid, None)
                try:
                    await client.call("session/close", {"sessionId": sid}, timeout=60)
                except Exception:
                    pass
            self.running.pop(tid, None)

    async def _apply_options(self, client, sid, options, tid):
        wanted = {}
        m = (self.agent.get("model") or "").strip()
        if m and "/" in m:
            prov, mod = m.split("/", 1)
            wanted["model"] = json.dumps([prov, mod], ensure_ascii=False, separators=(",", ":"))
        r = (self.agent.get("reasoning") or "").strip()
        if r:
            wanted["reasoning_effort"] = r
        for cfg_id, val in wanted.items():
            opt = next((o for o in options if o.get("id") == cfg_id), None)
            if opt and opt.get("currentValue") == val:
                continue
            try:
                await client.call("session/set_config_option", {"sessionId": sid, "configId": cfg_id, "value": val}, timeout=60)
            except Exception as e:
                self.router.on_agent_log(tid, f"⚠ 设置 {cfg_id} 失败，沿用默认：{e}", "system")

    async def test_connection(self, overrides=None):
        """两阶段：① dsh 二进制存在  ② 真起一个 ACP 会话发一句 OK 探针，拿 session/model 信息。

        必须是协程：Router 的 _test_agent 本身就在事件循环里，同步版
        `new_event_loop().run_until_complete()` 会抛
        "Cannot run the event loop while another loop is running"。
        """
        from attribution import classify
        merged = dict(self.agent)
        merged.update(overrides or {})
        t = DshAcpDriver(merged, self.router)
        started = time.time()
        if not t.online():
            return {"ok": False, "kind": "unreachable", "reason": "未找到 DeepSeek Harness（" + t._bin() + "）",
                    "model_id": merged.get("model") or "", "latency_ms": 0, "detail": "", "models": []}
        try:
            res = await t._probe_async()
        except Exception as e:
            res = classify(exception=e, model_id=merged.get("model") or "")
        finally:
            # 探针进程必须收掉，否则每点一次测试就多一个常驻 dsh
            try:
                if t.client is not None:
                    await t.client.close()
            except Exception:
                pass
        res["latency_ms"] = int((time.time() - started) * 1000)
        return res

    async def _probe_async(self):
        from attribution import classify
        client = self._client()
        await client.ensure()
        info = client.init_result or {}
        res = await client.call("session/new", {"cwd": self._default_cwd(), "mcpServers": []}, timeout=60)
        sid = res.get("sessionId")
        model_id = self._model_from_session(res) or (self.agent.get("model") or "")
        if not sid:
            return {"ok": False, "kind": "http_error", "reason": "ACP session/new 未返回 sessionId",
                    "model_id": model_id, "detail": "", "models": []}
        live = {"msg": "", "done": False}

        def on_update(u):
            if u.get("sessionUpdate") == "agent_message_chunk":
                live["msg"] += _content_text(u.get("content"))

        client.session_handlers[sid] = on_update
        try:
            await client.call("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "只回复两个字符：OK"}]},
                              timeout=90)
        except Exception as e:
            return classify(exception=e, model_id=self.agent.get("model") or "")
        finally:
            client.session_handlers.pop(sid, None)
        content = live["msg"].strip()
        r = classify(status=200, content=content, model_id=model_id)
        r["agent_info"] = info.get("agentInfo") or {}
        r["reply_preview"] = content[:200]
        return r

    @staticmethod
    def _model_from_session(res):
        """从 session/new 的 configOptions 里取当前生效的模型 ID。

        ACP 实际返回：{"id": "model", "category": "model", "type": "select",
                       "currentValue": "[\"provider\",\"model-name\"]"}
        —— currentValue 是**JSON 编码的数组**，解出来按 provider/model 拼。
        """
        def norm(v):
            if isinstance(v, dict):
                v = v.get("id") or v.get("value")
            if isinstance(v, str) and v.strip().startswith("["):
                try:
                    v = json.loads(v)
                except Exception:
                    return v.strip()
            if isinstance(v, (list, tuple)):
                return "/".join(str(x) for x in v if x not in (None, ""))
            return v.strip() if isinstance(v, str) else ""

        def pick(opts):
            for o in opts if isinstance(opts, list) else []:
                if not isinstance(o, dict):
                    continue
                tag = str(o.get("id") or o.get("configId") or o.get("category") or o.get("name") or "")
                if "model" not in tag.lower():
                    continue
                got = norm(o.get("currentValue", o.get("value")))
                if got:
                    return got
            return ""

        res = res or {}
        for key in ("configOptions", "config_options", "models", "availableModels"):
            got = pick(res.get(key))
            if got:
                return got
        meta = res.get("_meta") if isinstance(res.get("_meta"), dict) else {}
        return pick(meta.get("configOptions"))

    async def cancel(self, task_id):
        sid = self.running.get(task_id)
        if sid and self.client and self.client.alive:
            await self.client.notify("session/cancel", {"sessionId": sid})


# ---------------------------------------------------------------------------
# hermes-api：Hermes API Server（SSE）
# ---------------------------------------------------------------------------
def read_local_hermes():
    """读取本机 ~/.hermes/.env 的 API_SERVER_PORT / API_SERVER_KEY（只在 api_key_source=local 时用）。"""
    env = {}
    p = Path.home() / ".hermes" / ".env"
    try:
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    except Exception:
        return None, None
    port = env.get("API_SERVER_PORT") or "8642"
    return f"http://127.0.0.1:{port}", env.get("API_SERVER_KEY") or ""


def normalize_base(url):
    url = (url or "").strip().rstrip("/")
    for suf in ("/v1/chat/completions", "/v1"):
        if url.endswith(suf):
            url = url[: -len(suf)]
    return url


class HermesApiDriver(BaseDriver):
    """agent 配置：
      base_url        手填地址，如 http://127.0.0.1:8642（远程 Hermes 填对方 host:port）
      api_key         手填 API Key（存于 WebAI Router 数据目录 agents.json）
      api_key_source  manual（默认）/ local：自动读取本机 ~/.hermes/.env
      model           可选
      approval        auto（默认，危险命令自动允许一次）/ deny
      timeout_sec     默认 3600
    """
    kind = "hermes-api"
    default_concurrency = 1

    def __init__(self, agent, router):
        super().__init__(agent, router)
        self.running = {}
        self.health = None
        self.health_at = 0

    def _conn(self):
        if (self.agent.get("api_key_source") or "manual") == "local":
            base, key = read_local_hermes()
            return normalize_base(self.agent.get("base_url") or base), key or ""
        return normalize_base(self.agent.get("base_url")), (self.agent.get("api_key") or "").strip()

    def online(self):
        base, _ = self._conn()
        return bool(base)

    def status_text(self):
        base, key = self._conn()
        if not base:
            return "未配置地址"
        if self.running:
            return f"执行中 {len(self.running)} 项 · {base}"
        return f"{base}" + ("" if key else "（未填 API Key）")

    def _timeout(self):
        try:
            return int(self.agent.get("timeout_sec") or 3600)
        except Exception:
            return 3600

    def _req(self, method, path, body=None, timeout=15, stream=False):
        base, key = self._conn()
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if stream:
            req.add_header("Accept", "text/event-stream")
        if key:
            req.add_header("Authorization", "Bearer " + key)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(req, timeout=timeout)

    def _json(self, method, path, body=None, timeout=15):
        with self._req(method, path, body, timeout) as r:
            raw = r.read().decode("utf-8", "replace")
        return json.loads(raw) if raw.strip() else {}

    def test_connection(self, overrides=None):
        """两阶段探活：① 通道 + 模型列表/当前模型 ID  ② 极简探针验证模型真的有文本返回。

        overrides：表单里的临时配置（不必先保存即可测）。返回结构化归因，供 UI 直接渲染。
        """
        from attribution import classify, extract_sse_error, parse_models_payload

        probe_agent = dict(self.agent)
        probe_agent.update(overrides or {})
        t = HermesApiDriver(probe_agent, self.router)   # 临时实例：不落盘、不影响在跑的任务

        started = time.time()
        base, key = t._conn()
        if not base:
            return {"ok": False, "kind": "unreachable", "reason": "未填写 Hermes 地址", "model_id": "",
                    "latency_ms": 0, "detail": "", "models": []}

        models, health, err = [], {}, None
        # ① 通道
        try:
            health = t._json("GET", "/health", timeout=8)
        except Exception as e:
            err = e
            return classify(exception=e, model_id="")
        try:
            models = parse_models_payload(t._json("GET", "/v1/models", timeout=8))
        except Exception:
            models = []          # 没有 /v1/models 不算致命，继续探针

        model_id = (probe_agent.get("model") or "").strip()
        if not model_id or model_id == "hermes-agent":
            model_id = ""
            for m in models:
                cand = m.get("id") if isinstance(m, dict) else m
                if cand:
                    model_id = str(cand)
                    break
        # ② 极简探针：真的让模型回一句
        try:
            sid = t._json("POST", "/api/sessions", {"source": "api_server", "title": "WebAI 连接测试"}, timeout=10)
            sid = (sid.get("session") or sid).get("id") or (sid.get("session") or sid).get("session_id")
            text = ""
            if sid:
                text = t._probe_stream(sid, model_id)
            latency = int((time.time() - started) * 1000)
            if not sid:
                return {"ok": False, "kind": "http_error", "reason": "建会话失败：Hermes 未返回会话 ID",
                        "model_id": model_id, "latency_ms": latency, "detail": "", "models": list(models)}
            sse_err = extract_sse_error(text)
            content = text if not sse_err else ""
            res = classify(status=200 if not sse_err else None, content=content, sse_error=sse_err,
                           model_id=model_id, models=list(models))
            res["latency_ms"] = latency
            res["health"] = health
            res["reply_preview"] = (content or "").strip()[:200]
            return res
        except Exception as e:
            latency = int((time.time() - started) * 1000)
            res = classify(exception=e, model_id=model_id, models=list(models))
            res["latency_ms"] = latency
            return res

    def _probe_stream(self, sid, model_id):
        """发一句只要 OK 的探针，读 SSE 到结束，返回累计文本。"""
        body = {"message": "只回复两个字符：OK"}
        if model_id:
            body["model"] = model_id
        acc = []
        with self._req("POST", f"/api/sessions/{urllib.request.quote(sid)}/chat/stream", body,
                       timeout=45, stream=True) as r:
            if r.status != 200:
                raise RuntimeError(f"HTTP {r.status}: " + r.read(800).decode("utf-8", "replace"))
            event = None
            for raw in r:
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if line.startswith("event:"):
                    event = line[6:].strip()
                    continue
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if not payload or payload == "[DONE]":
                    continue
                try:
                    p = json.loads(payload)
                except Exception:
                    continue
                typ = event or str(p.get("type") or p.get("event") or "")
                event = None
                if typ == "assistant.delta" and p.get("delta"):
                    acc.append(p["delta"])
                elif typ == "assistant.completed" and isinstance(p.get("content"), str):
                    return p["content"]
                elif typ in ("error", "run.failed"):
                    return json.dumps({"error": p.get("error") or p.get("message") or payload}, ensure_ascii=False)
                elif typ in ("run.completed", "done"):
                    break
        return "".join(acc)

    async def dispatch(self, task_obj):
        base, _ = self._conn()
        if not base:
            raise RuntimeError("hermes-api 未配置地址")
        tid = task_obj["task_id"]
        self.running[tid] = {"run_id": None, "stop": False}
        asyncio.ensure_future(self._run(task_obj))

    async def _run(self, task_obj):
        tid = task_obj["task_id"]
        loop = asyncio.get_event_loop()
        state = self.running[tid]
        try:
            title = (task_obj.get("title") or tid)[:80]
            body = {"source": "api_server", "title": f"WebAI {tid} · {title}"}
            if self.agent.get("model") and self.agent.get("model") != "hermes-agent":
                body["model"] = self.agent["model"]
            sess = await loop.run_in_executor(None, lambda: self._json("POST", "/api/sessions", body, timeout=15))
            sess = sess.get("session") or sess
            sid = sess.get("id") or sess.get("session_id")
            if not sid:
                raise RuntimeError("Hermes 未返回会话 ID")
            self.router.on_agent_started(tid)
            base, _ = self._conn()
            self.router.on_agent_log(tid, f"▶ Hermes API（{base}）会话 {sid}", "system")
            prompt = build_executor_prompt(task_obj, self.agent)
            text = await loop.run_in_executor(None, lambda: self._stream(tid, sid, prompt, loop))
            report = extract_report(text)
            if report is None:
                report = synth_report(task_obj, 0, text[-8000:] or "(Hermes 没有输出文字)")
                if text.strip():
                    report["status"] = "success"
                    report["summary"] = text.strip()[:600]
            report.setdefault("task_id", tid)
            report.setdefault("hermes_session_id", sid)
            self.router.on_agent_report(tid, report, {"artifacts_dir": None})
        except Exception as e:
            self.router.on_agent_failed(tid, f"Hermes API：{type(e).__name__}: {e}")
        finally:
            self.running.pop(tid, None)

    def _log(self, loop, tid, line, stream):
        loop.call_soon_threadsafe(self.router.on_agent_log, tid, line, stream)

    def _stream(self, tid, sid, prompt, loop):
        state = self.running.get(tid) or {}
        body = {"message": prompt}
        if self.agent.get("model") and self.agent.get("model") != "hermes-agent":
            body["model"] = self.agent["model"]
        deadline = time.time() + self._timeout()
        acc, completed = [], None
        buf = ""
        with self._req("POST", f"/api/sessions/{urllib.request.quote(sid)}/chat/stream", body, timeout=self._timeout(), stream=True) as r:
            run_id = r.headers.get("X-Hermes-Run-Id")
            if run_id:
                state["run_id"] = run_id
            event, data_lines = None, []
            for raw in r:
                if time.time() > deadline:
                    self._stop(state)
                    raise RuntimeError(f"执行超时（>{self._timeout()} 秒）")
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if line.startswith("event:"):
                    event = line[6:].strip()
                    continue
                if line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
                    continue
                if line != "" or not data_lines:
                    continue
                data = "\n".join(data_lines)
                data_lines = []
                ev, event = event, None
                if data == "[DONE]":
                    break
                try:
                    p = json.loads(data)
                except Exception:
                    p = {}
                typ = ev if ev and ev != "message" else str(p.get("type") or p.get("event") or "")
                if p.get("run_id") and not state.get("run_id"):
                    state["run_id"] = p["run_id"]
                if typ == "assistant.delta":
                    d = p.get("delta") or ""
                    acc.append(d); buf += d
                    if "\n" in buf or len(buf) > 400:
                        self._log(loop, tid, buf.strip(), "stdout"); buf = ""
                elif typ == "tool.started":
                    self._log(loop, tid, f"🔧 {p.get('tool_name','tool')}" + (f"：{str(p.get('preview'))[:300]}" if p.get("preview") else ""), "tool")
                elif typ in ("tool.completed", "tool.failed"):
                    self._log(loop, tid, f"{'✅' if typ == 'tool.completed' else '❌'} {p.get('tool_name','tool')}" + (f"：{str(p.get('preview'))[:300]}" if p.get("preview") else ""), "tool")
                elif typ == "tool.progress" and p.get("tool_name") == "_thinking" and p.get("delta"):
                    self._log(loop, tid, "💭 " + str(p.get("delta"))[:600], "thinking")
                elif typ == "approval.request":
                    self._approve(loop, tid, state, p)
                elif typ == "assistant.completed":
                    if isinstance(p.get("content"), str):
                        completed = p["content"]
                elif typ in ("error", "run.failed"):
                    raise RuntimeError(str(p.get("error") or p.get("message") or "Hermes 运行失败")[:500])
                elif typ == "run.cancelled":
                    raise RuntimeError("Hermes 已取消运行")
                elif typ in ("run.completed", "done"):
                    break
        if buf.strip():
            self._log(loop, tid, buf.strip(), "stdout")
        return completed if completed is not None else "".join(acc)

    def _approve(self, loop, tid, state, p):
        run_id = p.get("run_id") or state.get("run_id")
        policy = (self.agent.get("approval") or "auto").lower()
        choice = "deny" if policy == "deny" else "once"
        desc = str(p.get("command") or p.get("description") or p.get("title") or "危险操作")[:200]
        self._log(loop, tid, f"🔐 Hermes 审批：{desc} → {'允许一次' if choice == 'once' else '拒绝'}", "system")
        if not run_id:
            return
        body = {"choice": choice}
        if p.get("request_id"):
            body["request_id"] = p["request_id"]
        try:
            self._json("POST", f"/v1/runs/{urllib.request.quote(run_id)}/approval", body, timeout=12)
        except Exception as e:
            self._log(loop, tid, f"⚠ 审批提交失败：{e}", "system")

    def _stop(self, state):
        rid = state.get("run_id")
        if rid:
            try:
                self._json("POST", f"/v1/runs/{urllib.request.quote(rid)}/stop", {}, timeout=5)
            except Exception:
                pass

    async def cancel(self, task_id):
        st = self.running.get(task_id)
        if st:
            await asyncio.get_event_loop().run_in_executor(None, lambda: self._stop(st))


EXT_DRIVERS = {"dsh": DshAcpDriver, "hermes-api": HermesApiDriver}
EXT_LABELS = {"dsh": "DeepSeek Harness 本地 Agent（ACP）", "hermes-api": "Hermes API Server（远程/本机）"}
