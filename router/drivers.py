#!/usr/bin/env python3
"""本地执行 Agent 驱动层：5 种驱动统一接口，Router 只和接口打交道。

  watchpaths  兼容现有 Hermes：写入 <bridge>/tasks/01_queued，由 launchd WatchPaths 唤醒，监听 reports/ 与状态目录
  file        通用文件信箱：inbox/ -> claimed/ -> outbox/R-*.json，logs/<id>.log 实时日志
  cli         Router 直接在本机拉起命令行 Agent（claude / codex / opencode / hermes …），stdout 实时转日志
  ssh         同 cli，但在远端主机上执行（prompt 经 stdin 传入）
  ws          远端 wbr_agent.py 主动连 Router /agent 通道，认领、推日志、交汇报（带租约心跳）

驱动向 Router 回调：
  router.on_agent_started(task_id)
  router.on_agent_log(task_id, line, stream)
  router.on_agent_report(task_id, report, extra)      # extra: {"artifacts_dir": Path | None}
  router.on_agent_failed(task_id, error)
"""
import asyncio
import json
import os
import re
import shlex
import tempfile
import time
from pathlib import Path

from bridge_service import TASK_STAGES, normalize_report, now_iso, redact

REPORT_BEGIN, REPORT_END = "<<<WBR_REPORT>>>", "<<<END_WBR_REPORT>>>"
DRIVER_TYPES = ("watchpaths", "file", "cli", "ssh", "ws", "dsh", "hermes-api")
DRIVER_LABELS = {
    "watchpaths": "WatchPaths 协议桥（现有 Hermes）",
    "file": "文件信箱（inbox/outbox）",
    "cli": "本机命令行 Agent",
    "ssh": "SSH 远端命令行 Agent",
    "ws": "WebSocket 远端 Agent（wbr_agent.py）",
    "dsh": "DeepSeek Harness 本地 Agent（ACP）",
    "hermes-api": "Hermes API Server（远程/本机）",
}


def _env():
    """子进程环境：补上 macOS GUI 启动时缺失的 homebrew / 系统路径。"""
    env = dict(os.environ)
    path = env.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    for extra in ("/opt/homebrew/bin", "/usr/local/bin"):
        if extra not in path:
            path = extra + ":" + path
    env["PATH"] = path
    return env


def atomic_write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".tmp_{path.name}")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


# ---------------------------------------------------------------------------
# 执行端提示词与汇报提取（cli / ssh / ws 共用）
# ---------------------------------------------------------------------------
def build_executor_prompt(task_obj, agent=None):
    """把任务单翻译成给命令行 Agent 的执行指令，并约定最终汇报的输出格式。"""
    brief = {k: task_obj.get(k) for k in ("task_id", "title", "objective", "risk_level", "constraints", "steps", "rollback_plan")}
    notes = (agent or {}).get("notes") or ""
    return (
        "你是本地执行 Agent，由 Web AI Router 派发了一个任务。请在当前机器上真实地逐步执行下面任务单中的 steps，"
        "按顺序执行，遇到失败如实记录，不要编造结果。\n"
        + (f"\n【本执行端环境备注】\n{notes}\n" if notes else "")
        + "\n【任务单】\n```json\n" + json.dumps(brief, ensure_ascii=False, indent=2) + "\n```\n\n"
        "【完成后必须输出汇报】全部执行完后，在回复的最末尾原样输出以下起止标记包裹的一段 JSON（纯文本，不要放进代码块）：\n"
        f"{REPORT_BEGIN}\n"
        '{"task_id":"' + str(task_obj.get("task_id", "")) + '","status":"success|partial|failed","summary":"一句话结论",'
        '"step_results":[{"id":"s1","action":"做了什么","command":"实际执行的命令","result":"关键输出（尽量完整保留明细）","exit_code":0,"ok":true}],'
        '"issues":[],"risks":[],"next_suggestions":[]}\n'
        f"{REPORT_END}\n"
        "汇报中不要出现明文密码、Token 或私钥。"
    )


def _repair_json(s):
    s = s.strip()
    s = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", s)
    s = re.sub(r"\s*```$", "", s)
    lb, rb = s.find("{"), s.rfind("}")
    if lb != -1 and rb != -1:
        s = s[lb:rb + 1]
    s = re.sub(r",\s*([}\]])", r"\1", s)
    return s


def extract_report(text):
    """从执行端输出中提取最后一段汇报 JSON。"""
    if not text:
        return None
    idx = text.rfind(REPORT_BEGIN)
    if idx == -1:
        return None
    end = text.find(REPORT_END, idx)
    body = text[idx + len(REPORT_BEGIN): end if end != -1 else len(text)]
    try:
        obj = json.loads(_repair_json(body), strict=False)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def synth_report(task_obj, rc, tail_text, reason=""):
    """执行端没按约定交汇报时，用退出码和输出尾部合成一份汇报，保证闭环不断。"""
    ok = rc == 0
    return {
        "task_id": task_obj.get("task_id"), "status": "success" if ok else "failed",
        "summary": (reason or ("执行端已退出（未按约定输出结构化汇报），以下为输出尾部" if ok else f"执行端异常退出（exit {rc}）")),
        "step_results": [{"id": "raw", "action": "执行端原始输出（尾部）", "command": "", "result": tail_text[-6000:], "exit_code": rc, "ok": ok}],
        "issues": [] if ok else [f"exit code {rc}"], "risks": [], "next_suggestions": [], "synthesized": True,
    }


def render_stream_json_line(line):
    """把 claude --output-format stream-json / codex --json 等结构化输出翻译成可读日志与正文片段。

    返回 (display_line or None, text_fragment or None, final_text or None)
    """
    try:
        obj = json.loads(line)
    except Exception:
        return line, line, None
    if not isinstance(obj, dict):
        return line, line, None
    t = obj.get("type", "")
    # Claude Code stream-json
    if t == "assistant" and isinstance(obj.get("message"), dict):
        disp, frag = [], []
        for c in obj["message"].get("content") or []:
            if not isinstance(c, dict):
                continue
            if c.get("type") == "text" and c.get("text"):
                disp.append(c["text"]); frag.append(c["text"])
            elif c.get("type") == "thinking" and c.get("thinking"):
                disp.append("💭 " + c["thinking"][:400])
            elif c.get("type") == "tool_use":
                inp = c.get("input") or {}
                brief = inp.get("command") or inp.get("file_path") or inp.get("pattern") or json.dumps(inp, ensure_ascii=False)[:300]
                disp.append(f"🔧 {c.get('name')}: {brief}")
        return ("\n".join(disp) or None), ("\n".join(frag) or None), None
    if t == "user" and isinstance(obj.get("message"), dict):
        for c in obj["message"].get("content") or []:
            if isinstance(c, dict) and c.get("type") == "tool_result":
                content = c.get("content")
                if isinstance(content, list):
                    content = "\n".join(x.get("text", "") for x in content if isinstance(x, dict))
                return f"↳ {str(content or '')[:600]}", None, None
        return None, None, None
    if t == "result":
        return f"✔ 结束（{obj.get('subtype', '')}）", None, obj.get("result") if isinstance(obj.get("result"), str) else None
    # Codex exec --json
    if t.startswith("item."):
        item = obj.get("item") or {}
        it = item.get("type") or item.get("item_type")
        if it in ("agent_message", "assistant_message") and item.get("text"):
            return item["text"], item["text"], None
        if it == "reasoning" and item.get("text"):
            return "💭 " + item["text"][:400], None, None
        if it == "command_execution":
            out = item.get("aggregated_output") or ""
            return f"$ {item.get('command', '')}" + (f"\n{out[-800:]}" if out and t == "item.completed" else ""), None, None
        return None, None, None
    if t in ("system", "turn.started", "turn.completed", "thread.started"):
        return None, None, None
    return line, None, None


class _ProcRunner:
    """拉起子进程、实时转发输出、提取汇报（cli / ssh / wbr_agent 共用逻辑）。"""

    def __init__(self, argv=None, shell_cmd=None, stdin_text=None, cwd=None, env=None, timeout_sec=3600, on_line=None):
        self.argv, self.shell_cmd = argv, shell_cmd
        self.stdin_text, self.cwd, self.env = stdin_text, cwd, env
        self.timeout_sec, self.on_line = timeout_sec, on_line
        self.proc = None

    async def run(self):
        kw = dict(stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                  cwd=self.cwd or None, env=self.env, limit=8 * 1024 * 1024)
        if self.shell_cmd is not None:
            self.proc = await asyncio.create_subprocess_shell(self.shell_cmd, executable="/bin/bash", **kw)
        else:
            self.proc = await asyncio.create_subprocess_exec(*self.argv, **kw)
        if self.stdin_text is not None:
            try:
                self.proc.stdin.write(self.stdin_text.encode("utf-8"))
                await self.proc.stdin.drain()
            except Exception:
                pass
        try:
            self.proc.stdin.close()
        except Exception:
            pass
        full_text, final_text, raw_tail = [], None, []

        async def pump():
            nonlocal final_text
            while True:
                b = await self.proc.stdout.readline()
                if not b:
                    break
                line = b.decode("utf-8", errors="replace").rstrip("\n")
                raw_tail.append(line)
                if len(raw_tail) > 400:
                    del raw_tail[:200]
                disp, frag, fin = render_stream_json_line(line)
                if frag:
                    full_text.append(frag)
                if fin:
                    final_text = fin
                if disp and self.on_line:
                    try:
                        self.on_line(disp)
                    except Exception:
                        pass

        timed_out = False
        try:
            await asyncio.wait_for(pump(), timeout=self.timeout_sec)
        except asyncio.TimeoutError:
            timed_out = True
            self.kill()
        rc = await self.proc.wait()
        text = (final_text or "") + "\n" + "\n".join(full_text)
        return rc, text, "\n".join(raw_tail), timed_out

    def kill(self):
        try:
            if self.proc and self.proc.returncode is None:
                self.proc.kill()
        except Exception:
            pass


def _fill_template(tpl, task_obj, prompt, prompt_file):
    return (tpl.replace("{prompt_file}", shlex.quote(str(prompt_file)))
               .replace("{task_id}", shlex.quote(task_obj.get("task_id", "")))
               .replace("{prompt}", shlex.quote(prompt)))


# ---------------------------------------------------------------------------
# 驱动基类
# ---------------------------------------------------------------------------
class BaseDriver:
    kind = "base"
    default_concurrency = 1

    def __init__(self, agent, router):
        self.agent, self.router = agent, router

    @property
    def agent_id(self):
        return self.agent.get("id", "")

    def concurrency(self):
        try:
            return max(1, int(self.agent.get("concurrency") or self.default_concurrency))
        except Exception:
            return self.default_concurrency

    def online(self):
        return True

    def status_text(self):
        return "在线待命" if self.online() else "离线"

    def artifacts_dir(self):
        return None

    async def dispatch(self, task_obj):
        raise NotImplementedError

    async def tick(self):
        """周期回调（目录轮询等），默认无事可做。"""

    async def cancel(self, task_id):
        """尽力取消，默认不支持。"""

    def describe(self):
        return {"online": self.online(), "status_text": self.status_text(), "kind": self.kind, "label": DRIVER_LABELS.get(self.kind, self.kind)}

    def test_connection(self, overrides=None):
        """默认探活：只报在线状态。真探活的驱动（cli / ssh / watchpaths / file）覆写此方法。"""
        return {"ok": self.online(), "kind": self.kind, "model_id": "", "latency_ms": 0,
                "reason": self.status_text() if self.online() else "驱动未就绪",
                "detail": "", "models": []}


# ---------------------------------------------------------------------------
# 1. watchpaths：现有 Hermes（launchd WatchPaths 唤醒），保持 v1.1 协议原样
# ---------------------------------------------------------------------------
class WatchPathsDriver(BaseDriver):
    kind = "watchpaths"
    default_concurrency = 99

    def __init__(self, agent, router):
        super().__init__(agent, router)
        self.root = Path(agent.get("target") or "").expanduser() if agent.get("target") else None
        rep = self.root / "reports" if self.root else None
        # 启动时已有的历史汇报视为已处理，避免重复审阅
        self.seen_reports = {p.name for p in rep.glob("R-*.json")} if (rep and rep.exists()) else set()
        self.known_stage = {}
        self.imported = False

    def online(self):
        return bool(self.root and (self.root / "tasks").exists())

    def status_text(self):
        return "协议桥在线 · WatchPaths 唤醒" if self.online() else "未找到协议桥目录"

    def artifacts_dir(self):
        return self.root

    async def dispatch(self, task_obj):
        if not self.online():
            raise RuntimeError(f"协议桥目录不存在: {self.root}")
        obj = dict(task_obj)
        obj.setdefault("protocol_version", "1.1")
        obj["deliverables"] = [f"reports/R-{obj['task_id']}.json"]
        atomic_write_json(self.root / "tasks" / "01_queued" / f"{obj['task_id']}.json", redact(obj))
        stale = self.root / "tasks" / "03_awaiting_approval" / f"{obj['task_id']}.json"
        if stale.exists():  # 已批准的高危单：从待批目录移除，避免两份
            stale.unlink(missing_ok=True)
        self.known_stage[obj["task_id"]] = "01_queued"

    def _stage_of(self, tid):
        for st in TASK_STAGES:
            if (self.root / "tasks" / st / f"{tid}.json").exists():
                return st
        return None

    def import_history(self):
        """把协议桥目录里的历史任务导入任务中心，右侧管线能看到全部记录。"""
        if self.imported or not self.online():
            return
        self.imported = True
        state_map = {"01_queued": "dispatched", "02_running": "running", "03_awaiting_approval": "awaiting_approval",
                     "04_done": "done", "05_failed": "failed"}
        for st in TASK_STAGES:
            d = self.root / "tasks" / st
            if not d.exists():
                continue
            for p in d.glob("*.json"):
                if p.name.startswith("."):
                    continue
                try:
                    j = json.loads(p.read_text(encoding="utf-8"))
                    tid = j.get("task_id") or p.stem
                    j["task_id"] = tid
                    rep = None
                    rf = self.root / "reports" / f"R-{tid}.json"
                    if rf.exists():
                        rep = normalize_report(json.loads(rf.read_text(encoding="utf-8")), j)
                    fin = (rep or {}).get("finished_at") or (time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(p.stat().st_mtime)) if st in ("04_done", "05_failed") else None)
                    self.router.store.import_if_missing(redact(j), self.agent, state_map[st], report=rep, finished_at=fin)
                    self.known_stage[tid] = st
                except Exception as e:
                    self.router.log_error(f"watchpaths import {p.name}: {e}")

    async def tick(self):
        if not self.online():
            return
        if not self.imported:
            self.import_history()
        # 1) 状态目录流转：01 -> 02 视为开始执行，05 无汇报视为失败
        for t in self.router.store.list(states=("dispatched", "running"), agent_id=self.agent_id, limit=200):
            tid = t["task_id"]
            st = self._stage_of(tid)
            if st and st != self.known_stage.get(tid):
                self.known_stage[tid] = st
                if st == "02_running":
                    self.router.on_agent_started(tid)
                elif st == "05_failed" and not any((self.root / "reports").glob(f"R-{tid}*.json")):
                    self.router.on_agent_failed(tid, "执行端将任务移入 05_failed 且未回写汇报")
        # 2) 新汇报（含非 Router 派发的任务，如 Gemini App 下发或 Hermes 主动汇报）
        rep_dir = self.root / "reports"
        if not rep_dir.exists():
            return
        for p in sorted(rep_dir.glob("R-*.json")):
            if p.name in self.seen_reports:
                continue
            self.seen_reports.add(p.name)
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
            except Exception as e:
                # 可能半写入：下轮重试
                self.seen_reports.discard(p.name)
                continue
            tid = raw.get("task_id") or re.sub(r"-r\d+$", "", p.stem.replace("R-", "", 1))
            if self.router.store.get(tid) is None:
                tdoc = None
                st = self._stage_of(tid)
                if st:
                    try:
                        tdoc = json.loads((self.root / "tasks" / st / f"{tid}.json").read_text(encoding="utf-8"))
                    except Exception:
                        tdoc = None
                tdoc = tdoc or {"task_id": tid, "title": raw.get("title") or tid, "objective": raw.get("summary", ""),
                                "created_at": raw.get("started_at") or raw.get("created_at") or now_iso(),
                                "kind": raw.get("kind", "")}
                tdoc["task_id"] = tid
                self.router.store.create(redact(tdoc), self.agent, state="running", origin={"external": True})
            self.router.on_agent_report(tid, raw, {"artifacts_dir": self.root})


# ---------------------------------------------------------------------------
# 2. file：通用文件信箱（任何能读写目录的 Agent 都能接）
# ---------------------------------------------------------------------------
class FileDriver(BaseDriver):
    """目录约定：
      inbox/<task_id>.json      Router 投递
      claimed/<task_id>.json    执行端认领（mv inbox -> claimed）即视为开始
      logs/<task_id>.log        执行端追加的实时日志（可选）
      outbox/R-<task_id>.json   执行端交回汇报
      artifacts/                附件（汇报 artifacts 字段引用）
    """
    kind = "file"
    default_concurrency = 4

    def __init__(self, agent, router):
        super().__init__(agent, router)
        self.root = Path(agent.get("target") or "").expanduser() if agent.get("target") else None
        self.log_offsets = {}
        if self.root:
            for sub in ("inbox", "claimed", "outbox", "logs", "artifacts"):
                try:
                    (self.root / sub).mkdir(parents=True, exist_ok=True)
                except Exception:
                    pass
        out = self.root / "outbox" if self.root else None
        self.seen = {p.name for p in out.glob("R-*.json")} if (out and out.exists()) else set()

    def online(self):
        return bool(self.root and (self.root / "inbox").exists())

    def status_text(self):
        return "信箱目录就绪" if self.online() else "信箱目录不可用"

    def artifacts_dir(self):
        return self.root

    async def dispatch(self, task_obj):
        if not self.online():
            raise RuntimeError(f"信箱目录不可用: {self.root}")
        obj = dict(task_obj)
        obj["executor_prompt"] = build_executor_prompt(task_obj, self.agent)
        obj["deliverables"] = [f"outbox/R-{obj['task_id']}.json"]
        atomic_write_json(self.root / "inbox" / f"{obj['task_id']}.json", redact(obj))

    async def tick(self):
        if not self.online():
            return
        for t in self.router.store.list(states=("dispatched", "running"), agent_id=self.agent_id, limit=200):
            tid = t["task_id"]
            if t["state"] == "dispatched" and (self.root / "claimed" / f"{tid}.json").exists():
                self.router.on_agent_started(tid)
            lf = self.root / "logs" / f"{tid}.log"
            if lf.exists():
                off = self.log_offsets.get(tid, 0)
                try:
                    with lf.open("rb") as f:
                        f.seek(off)
                        chunk = f.read(256 * 1024)
                    if chunk:
                        cut = chunk.rfind(b"\n")
                        if cut != -1:
                            self.log_offsets[tid] = off + cut + 1
                            for ln in chunk[:cut].decode("utf-8", errors="replace").splitlines():
                                self.router.on_agent_log(tid, ln, "file")
                except Exception:
                    pass
        for p in sorted((self.root / "outbox").glob("R-*.json")):
            if p.name in self.seen:
                continue
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            self.seen.add(p.name)
            tid = raw.get("task_id") or p.stem.replace("R-", "", 1)
            if self.router.store.get(tid) is None:
                self.router.store.create({"task_id": tid, "title": raw.get("title") or tid, "created_at": now_iso()}, self.agent,
                                         state="running", origin={"external": True})
            self.router.on_agent_report(tid, raw, {"artifacts_dir": self.root})


# ---------------------------------------------------------------------------
# 3. cli：本机命令行 Agent
# ---------------------------------------------------------------------------
class CliDriver(BaseDriver):
    """agent 配置：
      command     shell 命令模板。占位符 {prompt_file} {prompt} {task_id}；都没写时 prompt 经 stdin 传入
                  例：claude -p --output-format stream-json --verbose --permission-mode acceptEdits
                      codex exec --json --skip-git-repo-check -
                      hermes -z "$(cat)"
      cwd         工作目录（可选）
      timeout_sec 单任务最长执行秒数（默认 3600）
    """
    kind = "cli"

    def __init__(self, agent, router):
        super().__init__(agent, router)
        self.running = {}

    def online(self):
        return bool((self.agent.get("command") or "").strip())

    def status_text(self):
        if not self.online():
            return "未配置命令"
        return f"执行中 {len(self.running)} 项" if self.running else "在线待命"

    def _timeout(self):
        try:
            return int(self.agent.get("timeout_sec") or 3600)
        except Exception:
            return 3600

    def _build(self, task_obj, prompt, prompt_file):
        tpl = self.agent.get("command", "")
        uses_prompt = any(k in tpl for k in ("{prompt}", "{prompt_file}"))
        return _fill_template(tpl, task_obj, prompt, prompt_file), (None if uses_prompt else prompt)

    async def dispatch(self, task_obj):
        if not self.online():
            raise RuntimeError("cli 驱动未配置 command")
        tid = task_obj["task_id"]
        self.running[tid] = asyncio.create_task(self._run(task_obj))

    async def _run(self, task_obj):
        tid = task_obj["task_id"]
        prompt = build_executor_prompt(task_obj, self.agent)
        fd, pf = tempfile.mkstemp(prefix=f"wbr-{tid}-", suffix=".md")
        os.write(fd, prompt.encode("utf-8")); os.close(fd)
        try:
            cmd, stdin_text = self._build(task_obj, prompt, pf)
            self.router.on_agent_started(tid)
            self.router.on_agent_log(tid, f"▶ {self.kind}: {self._display_cmd(cmd)}", "system")
            env = dict(os.environ)
            env.setdefault("PATH", "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin")
            if "/opt/homebrew/bin" not in env["PATH"]:
                env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:" + env["PATH"]
            runner = _ProcRunner(shell_cmd=cmd, stdin_text=stdin_text, cwd=self.agent.get("cwd") or None, env=env,
                                 timeout_sec=self._timeout(), on_line=lambda ln: self.router.on_agent_log(tid, ln, "stdout"))
            self.running[tid + ":runner"] = runner
            rc, text, tail, timed_out = await runner.run()
            report = extract_report(text) or extract_report(tail)
            if report is None:
                report = synth_report(task_obj, rc if not timed_out else -9, tail,
                                      reason=(f"执行超时（>{self._timeout()} 秒）已终止" if timed_out else ""))
            report.setdefault("task_id", tid)
            report.setdefault("exit_code", rc)
            self.router.on_agent_report(tid, report, {"artifacts_dir": None})
        except Exception as e:
            self.router.on_agent_failed(tid, f"{type(e).__name__}: {e}")
        finally:
            self.running.pop(tid, None)
            self.running.pop(tid + ":runner", None)
            try:
                os.unlink(pf)
            except Exception:
                pass

    def _display_cmd(self, cmd):
        return cmd if len(cmd) < 300 else cmd[:300] + "…"

    def test_connection(self, overrides=None):
        """真起一次子进程：优先跑 `<bin> --version`，确认可执行文件存在且能启动。"""
        import subprocess
        from attribution import classify
        merged = dict(self.agent)
        merged.update(overrides or {})
        cmd = (merged.get("command") or "").strip()
        started = time.time()
        if not cmd:
            return {"ok": False, "kind": "unreachable", "reason": "未配置命令模板", "model_id": "",
                    "latency_ms": 0, "detail": "", "models": []}
        try:
            first = shlex.split(cmd)[0]
        except Exception:
            first = cmd.split()[0]
        binpath = first if os.path.isabs(first) else shutil.which(first)
        if not binpath:
            return {"ok": False, "kind": "unreachable", "reason": f"找不到可执行文件：{first}",
                    "model_id": "", "latency_ms": int((time.time() - started) * 1000), "detail": "", "models": []}
        try:
            p = subprocess.run([binpath, "--version"], capture_output=True, timeout=20, env=_env())
            out = (p.stdout + p.stderr).decode("utf-8", "replace").strip()[:300]
            latency = int((time.time() - started) * 1000)
            return {"ok": True, "kind": "ok", "reason": f"可执行：{binpath}",
                    "model_id": out.splitlines()[0][:80] if out else "", "latency_ms": latency,
                    "detail": out, "models": [], "reply_preview": out[:200]}
        except Exception as e:
            return classify(exception=e, model_id="")

    async def cancel(self, task_id):
        r = self.running.get(task_id + ":runner")
        if r:
            r.kill()


# ---------------------------------------------------------------------------
# 4. ssh：远端命令行 Agent
# ---------------------------------------------------------------------------
class SshDriver(CliDriver):
    """agent 配置：
      host     ssh 目标（~/.ssh/config 里的别名或 user@ip），如 hermes-mac
      command  远端执行的命令模板，默认 prompt 经 stdin 传入，例：hermes -z "$(cat)"
    """
    kind = "ssh"

    def online(self):
        return bool((self.agent.get("host") or "").strip() and (self.agent.get("command") or "").strip())

    def status_text(self):
        if not self.online():
            return "未配置 host / command"
        return f"执行中 {len(self.running)} 项" if self.running else f"SSH {self.agent.get('host')} 待命"

    def test_connection(self, overrides=None):
        """真跑一次 ssh echo OK，确认免密可达。"""
        import subprocess
        merged = dict(self.agent)
        merged.update(overrides or {})
        host = (merged.get("host") or "").strip()
        started = time.time()
        if not host:
            return {"ok": False, "kind": "unreachable", "reason": "未填写 SSH 主机", "model_id": "",
                    "latency_ms": 0, "detail": "", "models": []}
        opts = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=10"]
        extra = (merged.get("ssh_options") or "").strip()
        if extra:
            opts += shlex.split(extra)
        try:
            p = subprocess.run(["/usr/bin/ssh", *opts, host, "echo WAR_OK"], capture_output=True, timeout=25)
            out = (p.stdout + p.stderr).decode("utf-8", "replace").strip()
            latency = int((time.time() - started) * 1000)
            ok = p.returncode == 0 and "WAR_OK" in out
            return {"ok": ok, "kind": "ok" if ok else "unreachable",
                    "reason": "SSH 免密连通" if ok else f"SSH 连接失败（exit {p.returncode}）",
                    "model_id": "", "latency_ms": latency, "detail": out[:400], "models": [],
                    "reply_preview": out[:200]}
        except Exception as e:
            from attribution import classify
            return classify(exception=e, model_id="")

    def _build(self, task_obj, prompt, prompt_file):
        tpl = self.agent.get("command", "")
        uses_inline = "{prompt}" in tpl
        remote = tpl.replace("{prompt_file}", "/dev/stdin").replace("{task_id}", shlex.quote(task_obj.get("task_id", "")))
        if uses_inline:
            remote = remote.replace("{prompt}", shlex.quote(prompt))
        opts = "-o BatchMode=yes -o ConnectTimeout=15 -o ServerAliveInterval=30 -o ServerAliveCountMax=4"
        extra = (self.agent.get("ssh_options") or "").strip()
        cmd = f"/usr/bin/ssh {opts} {extra} {shlex.quote(self.agent.get('host'))} {shlex.quote(remote)}"
        return cmd, (None if uses_inline else prompt)


# ---------------------------------------------------------------------------
# 5. ws：远端主动连接的 Agent（wbr_agent.py）
# ---------------------------------------------------------------------------
class WsDriver(BaseDriver):
    kind = "ws"
    LEASE_SEC = 90

    def __init__(self, agent, router):
        super().__init__(agent, router)
        self.client = None
        self.info = {}
        self.last_seen = 0

    def attach(self, client, hello):
        self.client, self.info, self.last_seen = client, hello or {}, time.time()

    def detach(self, client):
        if self.client is client:
            self.client = None

    def online(self):
        return self.client is not None and not getattr(self.client, "closed", False)

    def status_text(self):
        if not self.online():
            return "等待 wbr_agent 连接"
        host = self.info.get("hostname") or ""
        return f"已连接 {host}".strip()

    def concurrency(self):
        try:
            return max(1, int(self.info.get("concurrency") or self.agent.get("concurrency") or 1))
        except Exception:
            return 1

    async def dispatch(self, task_obj):
        if not self.online():
            raise RuntimeError("ws agent 未连接")
        await self.client.send_json({"type": "task_assign", "task": redact(task_obj),
                                     "executor_prompt": build_executor_prompt(task_obj, self.agent)})
        self.router.store.update(task_obj["task_id"], lease_until=time.time() + self.LEASE_SEC)

    async def cancel(self, task_id):
        if self.online():
            await self.client.send_json({"type": "task_cancel", "task_id": task_id})

    async def handle_message(self, data):
        t = data.get("type")
        self.last_seen = time.time()
        tid = data.get("task_id")
        if t == "heartbeat":
            for rid in data.get("running") or []:
                self.router.store.update(rid, lease_until=time.time() + self.LEASE_SEC)
            await self.client.send_json({"type": "pong", "ts": time.time()})
        elif t == "task_claimed" and tid:
            self.router.store.update(tid, lease_until=time.time() + self.LEASE_SEC)
            self.router.on_agent_started(tid)
        elif t == "task_log" and tid:
            self.router.store.update(tid, lease_until=time.time() + self.LEASE_SEC)
            self.router.on_agent_log(tid, data.get("line", ""), data.get("stream") or "stdout")
        elif t == "task_report" and tid:
            self.router.on_agent_report(tid, data.get("report") or {}, {"artifacts_dir": None})
        elif t == "task_failed" and tid:
            self.router.on_agent_failed(tid, data.get("error") or "agent reported failure")

    async def tick(self):
        now = time.time()
        for t in self.router.store.list(states=("dispatched", "running"), agent_id=self.agent_id, limit=200):
            lease = t.get("lease_until") or 0
            if lease and lease < now:
                if (t.get("attempts") or 0) < 2:
                    self.router.store.add_log(t["task_id"], "⚠ 租约过期（执行端失联），重新排队", "system")
                    self.router.store.update(t["task_id"], state="queued", lease_until=0)
                else:
                    self.router.on_agent_failed(t["task_id"], "执行端失联且租约多次过期")


DRIVER_CLASSES = {
    "watchpaths": WatchPathsDriver,
    "file": FileDriver,
    "cli": CliDriver,
    "ssh": SshDriver,
    "ws": WsDriver,
}


def make_driver(agent, router):
    from drivers_ext import EXT_DRIVERS  # 延迟导入，避免循环依赖
    DRIVER_CLASSES.update(EXT_DRIVERS)
    t = agent.get("type") or "watchpaths"
    if t == "file_bridge":  # 旧注册表兼容
        t = "watchpaths"
    return DRIVER_CLASSES.get(t, WatchPathsDriver)(agent, router)
