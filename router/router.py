#!/usr/bin/env python3
"""Web AI Router：多浏览器多大脑调度 + 流式转发 + 独立多 Agent 任务中心。

与 v1 的区别：
- 任务状态由 Router 自己的 SQLite 任务中心掌管，不再依赖单一协议桥目录；
- 5 种执行驱动：watchpaths（现有 Hermes）/ file / cli / ssh / ws，汇报来自哪个 Agent 都能收到并自动审阅；
- 网页 AI 回复实时流式推送到控制台（含深度思考），请求有 watchdog，不会再静默挂死；
- 超时不再冷却，只有额度用尽才冷却。
"""
import argparse
import asyncio
import inspect
import hashlib
import json
import os
import re
import secrets
import shutil
import sys
import time
import traceback
import urllib.parse
from pathlib import Path

from bridge_service import (
    build_dispatch_prompt,
    build_review_prompt,
    envelope_pattern,
    load_agents,
    load_artifacts_text,
    next_task_id,
    normalize_report,
    now_iso,
    parse_task_envelope,
    parse_task_envelopes,
    parse_ts,
    pick_agent,
    plist_path,
    redact,
    render_fallback_markdown,
    save_agents,
    set_launchd_autostart,
    upsert_agent,
)
from drivers import DRIVER_LABELS, DRIVER_TYPES, WsDriver, make_driver
from store import TaskStore
from ws_transport import WSClient, accept_ws_handshake, load_history, load_or_create_token, save_history, write_http_response

DEFAULT_COOLDOWN_SEC = 3 * 3600      # 额度用尽的默认冷却
MAX_FAILOVER_RETRIES = 8
ACK_TIMEOUT_SEC = 25                 # 派单后多久没收到标签页 ack 视为没送达
IDLE_TIMEOUT_SEC = 180               # 已开始后多久完全无进展（无 token / DOM 变化 / 网络心跳）
HARD_CAP_SEC = 20 * 60               # 单次请求绝对上限（给深度思考留足时间）
FINALIZE_GRACE_SEC = 15              # 请求标签页交出现有内容的等待时间
ORPHAN_GRACE_SEC = 60                # 浏览器断线后等待重连的时间
REVIEW_CAP_SEC = 10 * 60             # 审阅请求总上限，超时降级为本地模板
PLATFORM_ORDER = ["claude", "gemini", "chatgpt", "grok", "deepseek"]
KNOWN_BROWSERS = {"Chrome", "Edge", "Brave", "Opera", "Vivaldi", "Arc", "Chromium", "Safari", "Firefox"}
# 自动编号形态（Chrome-1 / Edge-2…）。不是这个形态的标签视为用户自定义名，原样保留。
AUTO_LABEL_RE = re.compile(r"^(%s)-\d+$" % "|".join(sorted(KNOWN_BROWSERS, key=len, reverse=True)))
WORKER_STATE_LABEL = {"READY": "就绪", "BUSY": "生成中", "COOLDOWN": "限额冷却中",
                      "NEEDS_HUMAN": "需人工验证", "ERROR": "出错"}
STATE_LABEL_UI = {"queued": "pending", "dispatched": "queued", "running": "running",
                  "awaiting_approval": "awaiting_approval", "done": "done", "failed": "failed"}


def _slug(s):
    s = re.sub(r"[^a-zA-Z0-9]+", "-", str(s or "")).strip("-").lower()
    return (s or "agent")[:24]


class BrainRouter:
    """多网页 AI 路由器 + 多 Agent 任务调度中心。"""

    def __init__(self, token, bridge_dir, static_dir, port=18865, data_dir=None):
        self.token, self.bridge_dir = token, bridge_dir
        self.static_dir, self.port = Path(static_dir), port
        self.started_at = time.time()
        self.cipher = f"TASK-{hashlib.sha256(token.encode()).hexdigest()[:6].upper()}"
        self.clients, self.workers, self.pending, self.cooldowns = {}, {}, {}, {}
        self.workers_view = {}     # 去重后对外展示的节点（唯一真相）
        self.task_contexts, self.reviewing_tasks = {}, set()
        self.recent_requests = {}
        self.sse_clients = set()
        self.data_dir = Path(data_dir) if data_dir else (Path.home() / ".webai-router")
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.agents_file = self.data_dir / "agents.json"
        self.history_file = self.data_dir / "messages.json"
        self.browser_labels_file = self.data_dir / "browser_labels.json"
        self.disabled_file = self.data_dir / "disabled_workers.json"
        self.browser_labels = self._load_json(self.browser_labels_file, {})
        self.disabled_keys = set(self._load_json(self.disabled_file, []))
        self.conflicts = {}          # (platform, tab_id, url) -> {ext_ids:set, at:ts}  双扩展冲突告警
        self.store = TaskStore(self.data_dir / "wbr.db")
        self.agents = load_agents(self.agents_file, self.bridge_dir)
        self.messages = load_history(self.history_file)
        self.drivers = {}
        self.error_log = []
        self.rebuild_drivers()

    # ------------------------------------------------------------------ 基础
    def log_error(self, msg):
        line = f"[{now_iso()}] {msg}"
        self.error_log.append(line)
        self.error_log = self.error_log[-200:]
        print(line, file=sys.stderr, flush=True)

    @staticmethod
    def _load_json(path, default):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return default

    def _save_json(self, path, obj):
        try:
            tmp = path.with_name(".tmp_" + path.name)
            tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(path)
        except Exception as e:
            self.log_error(f"save {path.name} failed: {e}")

    def relabel_browsers(self):
        """在线同系浏览器按 client_id 顺排 1..N；离线自动名直接丢弃（不占号），自定义名不动。

        之前是「谁先连谁占号、断了也不还」，跑过几轮测试就会把号段顶到 Chrome-7。
        """
        keep, groups = {}, {}
        for cid, label in list(self.browser_labels.items()):
            m = AUTO_LABEL_RE.match((label or "").strip())
            if not m:
                keep[cid] = label                       # 自定义名：原样保留
                continue
            if cid in self.clients:                     # 只有在线客户端参与紧凑编号
                groups.setdefault(m.group(1), []).append(cid)
        for base, cids in groups.items():
            for i, cid in enumerate(sorted(cids), 1):
                keep[cid] = f"{base}-{i}"
        if keep != self.browser_labels:
            self.browser_labels = keep
            self._save_json(self.browser_labels_file, self.browser_labels)

    def browser_label_for(self, client_id, raw_label=""):
        """自定义名原样保留；自动名按「当前在线」紧凑顺排（1 个 Chrome 就是 Chrome-1）。

        同一 client_id 重连拿回同一个号 → 多开浏览器/独立 Profile 各自稳定。
        """
        raw = (raw_label or "").strip()
        prev = (self.browser_labels.get(client_id) or "").strip()
        custom = ""
        for cand in (raw, prev):
            # 裸浏览器名（Chrome/Edge…）走自动编号；只有真正的自定义名才原样保留
            if cand and cand not in KNOWN_BROWSERS and not AUTO_LABEL_RE.match(cand):
                custom = cand
                break
        if custom:
            if self.browser_labels.get(client_id) != custom:
                self.browser_labels[client_id] = custom
                self._save_json(self.browser_labels_file, self.browser_labels)
            return custom
        m = AUTO_LABEL_RE.match(raw) or AUTO_LABEL_RE.match(prev)
        base = m.group(1) if m else (raw or prev or "Browser")
        self.relabel_browsers()                         # 先把在线的重排紧凑
        if client_id in self.browser_labels:
            return self.browser_labels[client_id]       # 重连：拿回重排后的号，不再另取
        used = set(self.browser_labels.values())
        n = 1
        while f"{base}-{n}" in used:
            n += 1
        label = f"{base}-{n}"
        self.browser_labels[client_id] = label
        self._save_json(self.browser_labels_file, self.browser_labels)
        return label

    def rebuild_drivers(self):
        old = self.drivers
        self.drivers = {}
        for a in self.agents:
            if not a.get("enabled", True):
                continue
            prev = old.get(a["id"])
            if prev is not None and prev.kind == (a.get("type") or "watchpaths"):
                prev.agent = a
                if hasattr(prev, "root"):
                    prev.root = Path(a.get("target") or "").expanduser() if a.get("target") else None
                self.drivers[a["id"]] = prev
            else:
                self.drivers[a["id"]] = make_driver(a, self)

    def get_agent(self, agent_id=None):
        return pick_agent(self.agents, self.bridge_dir, agent_id)

    def agents_with_status(self):
        out = []
        for a in self.agents:
            d = self.drivers.get(a["id"])
            info = d.describe() if d else {"online": False, "status_text": "已停用", "kind": a.get("type"), "label": DRIVER_LABELS.get(a.get("type"), a.get("type"))}
            item = dict(a)
            item["_has_key"] = bool(item.pop("api_key", ""))
            item.update({"_online": info["online"], "_status": info["status_text"], "_label": info["label"],
                         "_active": self.store.count_active(a["id"]),
                         "_location": self._agent_location(a)})
            out.append(item)
        return out

    def add_chat(self, role, text, meta=None):
        msg_id = secrets.token_hex(4)
        self.messages.append({"id": msg_id, "ts": now_iso(), "role": role, "text": text, "meta": meta or {}})
        self.messages = self.messages[-150:]
        self._persist_messages()
        self.broadcast({"type": "state_changed"})
        return msg_id

    def find_message(self, pred):
        for m in reversed(self.messages):
            if pred(m):
                return m
        return None

    def _persist_messages(self):
        save_history(self.history_file, redact(self.messages[-120:]))

    # ------------------------------------------------------------------ SSE 推送
    def broadcast(self, event):
        if not self.sse_clients:
            return
        data = ("data: " + json.dumps(event, ensure_ascii=False) + "\n\n").encode("utf-8")
        for w in list(self.sse_clients):
            try:
                w.write(data)
            except Exception:
                self.sse_clients.discard(w)

    async def _handle_sse(self, writer):
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream; charset=utf-8\r\nCache-Control: no-cache\r\nConnection: keep-alive\r\n\r\n")
        writer.write(b"retry: 1500\n\n")
        self.sse_clients.add(writer)
        # 新连上的控制台补发当前正在流式生成的请求
        for req in list(self.pending.values()):
            if req.get("partial"):
                self.broadcast_stream(req)
        try:
            while not writer.is_closing():
                await asyncio.sleep(15)
                writer.write(b": keepalive\n\n")
                await writer.drain()
        except Exception:
            pass
        finally:
            self.sse_clients.discard(writer)
            try:
                writer.close()
            except Exception:
                pass

    def broadcast_stream(self, req):
        w = self.workers.get(req.get("worker_id") or "", {})
        p = req.get("partial") or {}
        self.broadcast({
            "type": "stream", "request_id": req["request_id"], "kind": req.get("kind"),
            "worker_id": req.get("worker_id"), "platform": w.get("platform") or req.get("platform"), "browser": w.get("browser"),
            "answer": p.get("answer", ""), "thinking": p.get("thinking", ""), "phase": p.get("phase", ""),
            "seq": p.get("seq", 0), "started_at": req.get("dispatched_at"), "task_title": req.get("task_title"),
            "cipher": self.cipher,
        })

    # ------------------------------------------------------------------ 节点启停 / 去重
    @staticmethod
    def worker_key(w):
        """停用列表用的稳定键：优先账号指纹（换标签页/换扩展也认得出），否则退到 client+平台+标签。"""
        fp = w.get("account_fp") or ""
        if fp:
            return f"fp:{w.get('platform','')}:{fp}"
        return f"tab:{w.get('client_id','')}:{w.get('platform','')}:{w.get('tab_id','')}"

    def is_disabled(self, w):
        return self.worker_key(w) in self.disabled_keys

    def set_disabled(self, w, disabled):
        key = self.worker_key(w)
        if disabled:
            self.disabled_keys.add(key)
        else:
            self.disabled_keys.discard(key)
        self._save_json(self.disabled_file, sorted(self.disabled_keys))

    @staticmethod
    def account_slot(url):
        """Google 系同浏览器多账号是不同槽位（/u/0、/u/1）；其它平台没有槽位概念，返回空。"""
        m = re.search(r"/u/(\d+)", url or "")
        return m.group(1) if m else ""

    def dedupe_workers(self, live):
        """两级去重：

        1) 有 account_fp：(platform, account_fp) 为键 → 同平台同账号只留 1 个最活跃的；
        2) 无 fp：同浏览器 Profile（相同 client_id）+ 同平台 + 同账号槽位（/u/N）合并为 1 个，
           避免同浏览器开多标签就出现好几个重复 Gemini；不同 client_id（多浏览器/多 Profile）
           一律各自保留，绝不误杀。
        """
        out, by_account, by_tab = {}, {}, {}
        for w in live:
            fp = w.get("account_fp") or ""
            plat = w.get("platform", "")
            if fp:
                key = (plat, fp)
                cur = by_account.get(key)
                if cur is None:
                    by_account[key] = w
                    out[w["worker_id"]] = w
                else:
                    # 同账号多标签：保留最活跃的（BUSY > READY），并把被折叠的标签记下来
                    keep, drop = self._pick_active(cur, w)
                    by_account[key] = keep
                    out.pop(drop["worker_id"], None)
                    out[keep["worker_id"]] = keep
                    keep.setdefault("mirrors", []).append(drop.get("tab_id"))
                continue
            # 键必须带 client_id：不同浏览器/Profile 的 tab_id 会撞车，不能互相吞掉
            tkey = (w.get("client_id"), plat, self.account_slot(w.get("url")))
            cur = by_tab.get(tkey)
            if cur is None:
                by_tab[tkey] = w
                out[w["worker_id"]] = w
                continue
            # 同一标签页被重复上报（同一扩展重扫，或同浏览器装了两个扩展）→ 只留最活跃的一条
            keep, drop = self._pick_active(cur, w)
            by_tab[tkey] = keep
            out.pop(drop["worker_id"], None)
            out[keep["worker_id"]] = keep
            ea, eb = cur.get("ext_id"), w.get("ext_id")
            same_browser = cur.get("client_id") == w.get("client_id")
            if same_browser and ea and eb and ea != eb:
                # 同一个浏览器里装了两个扩展，上报了同一个标签页 → 告警让用户停用其中一个
                keep["conflict"] = {"ext_ids": sorted({ea, eb}),
                                    "hint": "同一浏览器检测到两个 WebAI Router 扩展，请停用其中一个"}
                self.conflicts[tkey] = {"at": time.time(), "ext_ids": keep["conflict"]["ext_ids"]}
        return list(out.values())

    @staticmethod
    def _pick_active(a, b):
        """同账号/同标签组内挑「更该保留」的那个：BUSY 优先，其次最近有活动，最后按 worker_id 稳定。"""
        rank = {"BUSY": 0, "READY": 1}
        ra = (rank.get(a.get("status"), 2), -(a.get("last_seen") or 0), str(a.get("worker_id")))
        rb = (rank.get(b.get("status"), 2), -(b.get("last_seen") or 0), str(b.get("worker_id")))
        return (a, b) if ra <= rb else (b, a)

    # ------------------------------------------------------------------ 网页大脑调度
    def pick_worker(self, preferred=None, exclude=None):
        now, ex, cands = time.time(), exclude or set(), []
        for wid, w in self.workers.items():
            if wid in ex or w.get("client_id") not in self.clients:
                continue
            if self.is_disabled(w):
                continue                     # 已停用：自动轮询 / failover / 自动审阅全链路排除
            if w.get("status") == "COOLDOWN" and w.get("cooldown_until", 0) <= now:
                w["status"], w["cooldown_until"] = "READY", 0
            if w.get("status") != "READY":
                continue
            plat = w.get("platform", "")
            p_rank = PLATFORM_ORDER.index(plat) if plat in PLATFORM_ORDER else 99
            pref_rank = 0 if (preferred and wid == preferred) else (1 if (preferred and plat == preferred) else 2)
            cands.append((pref_rank, p_rank, wid, w))
        cands.sort(key=lambda x: (x[0], x[1], x[2]))
        return cands[0][3] if cands else None

    async def dispatch_user_prompt(self, user_text, preferred=None, auto_bridge=True, agent_id=None):
        if not user_text:
            return {"ok": False, "error": "empty_prompt"}
        req_id = f"req-{int(time.time())}-{secrets.token_hex(3)}"
        agent = self.get_agent(agent_id)
        use_cipher = bool(auto_bridge and agent)
        self.add_chat("user", user_text, {"request_id": req_id})
        roster = [a for a in self.agents_with_status() if a.get("enabled", True)]
        req = {
            "request_id": req_id, "kind": "chat", "user_text": user_text,
            "prompt": build_dispatch_prompt(user_text, agent, self.cipher, roster) if use_cipher else user_text,
            "preferred": preferred, "auto_bridge": use_cipher, "agent": agent, "tried": set(),
            "created_at": time.time(),
        }
        self.pending[req_id] = req
        return await self._try_dispatch(req)

    async def _try_dispatch(self, req):
        is_review = req.get("kind") == "review"
        w = None if len(req["tried"]) >= MAX_FAILOVER_RETRIES else self.pick_worker(req.get("preferred"), req["tried"])
        if not w:
            self.pending.pop(req["request_id"], None)
            if req.get("partial", {}).get("answer"):
                self._deliver(req, req.get("worker_id"), req.get("platform", ""), req["partial"]["answer"], "", partial=True)
                return {"ok": False, "error": "no_available_worker_partial_delivered"}
            if is_review:
                self._finalize_review_fallback(req)
            else:
                msg = "所有可用大脑均不可用或冷却中。" if len(req["tried"]) >= MAX_FAILOVER_RETRIES else "暂无 READY 状态的网页 AI 标签页。"
                self.add_chat("system", msg)
            self.broadcast({"type": "stream_end", "request_id": req["request_id"]})
            return {"ok": False, "error": "no_available_worker"}
        wid = w["worker_id"]
        req["tried"].add(wid)
        w["status"] = "BUSY"
        now = time.time()
        req.update({"worker_id": wid, "platform": w.get("platform"), "state": "dispatched", "dispatched_at": now,
                    "last_activity": now, "partial": {}, "finalizing": False, "orphan_since": None})
        if not is_review:
            self.add_chat("system", f"已调度至 [{w['browser']} / {w['platform'].upper()}] 处理中...", {"request_id": req["request_id"], "dispatch_notice": True})
        try:
            await self.clients[w["client_id"]].send_json({
                "type": "dispatch_prompt", "request_id": req["request_id"],
                "worker_id": wid, "tab_id": w["tab_id"], "prompt": req["prompt"]
            })
        except Exception as e:
            self.log_error(f"dispatch send failed {wid}: {e}")
            w["status"] = "READY"
            return await self._try_dispatch(req)
        return {"ok": True, "request_id": req["request_id"], "worker_id": wid}

    async def _failover(self, req, reason, notify=True):
        """把请求从当前标签页撤下并切到下一个大脑（不冷却当前标签）。"""
        wid = req.get("worker_id")
        w = self.workers.get(wid or "")
        if w and w.get("status") == "BUSY":
            w["status"] = "READY"
        if w and w.get("client_id") in self.clients:
            try:
                await self.clients[w["client_id"]].send_json({"type": "cancel_request", "request_id": req["request_id"], "tab_id": w.get("tab_id")})
            except Exception:
                pass
        if notify and req.get("kind") != "review":
            self.add_chat("system", f"⚠ [{wid}] {reason}，自动切换备用大脑...")
        if req.get("preferred") in (wid, (w or {}).get("platform")):
            req["preferred"] = None
        self.broadcast({"type": "stream_end", "request_id": req["request_id"]})
        await self._try_dispatch(req)

    async def handle_ws_message(self, client, data):
        t = data.get("type")
        if t == "ping":
            await client.send_json({"type": "pong", "ts": time.time()})
        elif t == "register_workers":
            self._sync_client_workers(client, data.get("workers", []))
        elif t == "worker_event":
            await self._handle_worker_event(client, data)
        elif t == "client_log":
            for ln in (data.get("lines") or [])[-50:]:
                self.log_error(f"ext[{client.client_id}] {ln}")

    def _sync_client_workers(self, client, raw_workers):
        cid, now, seen = client.client_id, time.time(), set()
        for raw_w in raw_workers:
            w = dict(raw_w)
            plat = w.get("platform", "unknown")
            wid = f"{cid}:{plat}:{w.get('tab_id', '')}"
            w.update({"worker_id": wid, "client_id": cid, "browser": client.browser_label,
                      "last_seen": now,
                      "account_fp": (w.get("account_fp") or "")[:32],
                      "ext_id": (w.get("ext_id") or "")[:64],
                      "url": (w.get("url") or "")[:500],
                      "window_id": w.get("window_id")})
            seen.add(wid)
            prev = self.workers.get(wid, {})
            prev_st = prev.get("status")
            cd_until = max(prev.get("cooldown_until", 0), self.cooldowns.get(wid, 0))
            w["cooldown_until"] = cd_until
            if cd_until > now:
                w["status"] = "COOLDOWN"
            else:
                self.cooldowns.pop(wid, None)
                busy_for_real = any(r.get("worker_id") == wid for r in self.pending.values())
                if prev_st == "NEEDS_HUMAN" and w.get("status") == "READY":
                    w["status"] = prev_st
                elif prev_st == "BUSY" and busy_for_real:
                    w["status"] = "BUSY"
                elif w.get("status") == "BUSY" and not busy_for_real:
                    w["status"] = "READY"   # 请求已结束，标签不应永远卡在 BUSY
            self.workers[wid] = w
        for wid in [k for k, v in self.workers.items() if v.get("client_id") == cid and k not in seen]:
            del self.workers[wid]
        self._rebuild_visible_workers()
        self.broadcast({"type": "state_changed"})

    def _rebuild_visible_workers(self):
        """对全部在线客户端的 worker 做三级去重，结果写回 self.workers_view（对外展示的唯一真相）。"""
        self.relabel_browsers()      # 在线紧凑重编号（离线旧号不占位）
        live = [w for w in self.workers.values() if w.get("client_id") in self.clients]
        kept = self.dedupe_workers(live)
        for w in kept:
            w["browser"] = self.browser_labels.get(w.get("client_id")) or w.get("browser")
            w["disabled"] = self.is_disabled(w)
            w["status_label"] = WORKER_STATE_LABEL.get(w.get("status"), w.get("status"))
        self.workers_view = {w["worker_id"]: w for w in kept}

    def _resolve_worker(self, client, data):
        wid = data.get("worker_id")
        w = self.workers.get(wid)
        if not w:
            for cid_w, cand in self.workers.items():
                if cand.get("client_id") == client.client_id and cand.get("platform") == data.get("platform"):
                    return cid_w, cand
        return wid, w

    async def _handle_worker_event(self, client, data):
        wid, w = self._resolve_worker(client, data)
        ev, req_id = data.get("event"), data.get("request_id")
        req = self.pending.get(req_id) if req_id else None
        # 事件来自已被撤下的旧标签：只接受迟到的完整回复
        stale = bool(req and req.get("worker_id") and wid and req.get("worker_id") != wid)
        now = time.time()

        if ev in ("busy", "progress", "stream_update") and req and not stale:
            req["last_activity"] = now
            req["orphan_since"] = None
            if req.get("state") == "dispatched":
                req["state"] = "acked"
            if ev == "stream_update":
                p = req.setdefault("partial", {})
                seq = int(data.get("seq") or 0)
                if seq >= p.get("seq", -1):
                    p.update({"answer": data.get("text", ""), "thinking": data.get("thinking", ""),
                              "phase": data.get("phase", ""), "seq": seq})
                    req["state"] = "streaming"
                    self.broadcast_stream(req)
            return

        if ev == "reply_done":
            if w:
                w["status"] = "READY"
            if req and not stale:
                self.pending.pop(req_id, None)
                self.broadcast({"type": "stream_end", "request_id": req_id})
                await self._on_reply_done(req, wid, data)
            else:
                await self._on_late_reply(req_id, wid, data)
            return

        if ev == "reply_rich":
            self._attach_rich(req_id, data.get("html") or "")
            return

        if ev == "reply_media":
            self._attach_media(req_id, data)
            return

        if ev in ("quota_exhausted", "timeout", "needs_human", "error"):
            if w:
                if ev == "quota_exhausted":
                    try:
                        cd = int(data.get("cooldown_sec") or 0)
                    except Exception:
                        cd = 0
                    cd = cd if 60 <= cd <= 24 * 3600 else DEFAULT_COOLDOWN_SEC
                    until = now + cd
                    w["status"], w["cooldown_until"] = "COOLDOWN", until
                    self.cooldowns[wid] = until
                elif ev == "needs_human":
                    w["status"] = "NEEDS_HUMAN"
                else:
                    w["status"] = "READY"   # 超时 / 错误不冷却
            if not req or stale:
                return
            if ev == "timeout" and (req.get("partial") or {}).get("answer"):
                self.pending.pop(req_id, None)
                self.broadcast({"type": "stream_end", "request_id": req_id})
                self._deliver(req, wid, data.get("platform", ""), req["partial"]["answer"], "", partial=True)
                return
            label = {"quota_exhausted": "额度用尽，已冷却", "timeout": "生成超时", "needs_human": "需要人工处理（登录/验证码）", "error": "标签页出错"}[ev]
            detail = data.get("detail") or ""
            await self._failover(req, f"{ev}: {label}{(' · ' + detail) if detail else ''}")

    async def _on_reply_done(self, req, wid, data):
        txt = data.get("text", "") or (req.get("partial") or {}).get("answer", "")
        self._deliver(req, wid, data.get("platform", ""), txt, data.get("html") or "", partial=bool(data.get("partial")))

    def _clean_html(self, raw_html):
        raw_html = (raw_html or "")[:2000000]
        if not raw_html:
            return ""
        c = re.escape(self.cipher)
        p1 = re.compile(rf"(?:<pre[^>]*>\s*<code[^>]*>\s*)?(?:<<<|===)HERMES_EXEC:{c}(?:>>>|===)[\s\S]*?(?:<<<|===)END_HERMES_EXEC(?:>>>|===)(?:\s*</code>\s*</pre>)?")
        p2 = re.compile(rf"(?:<pre[^>]*>\s*<code[^>]*>\s*)?&lt;&lt;&lt;HERMES_EXEC:{c}&gt;&gt;&gt;[\s\S]*?&lt;&lt;&lt;END_HERMES_EXEC&gt;&gt;&gt;(?:\s*</code>\s*</pre>)?")
        return p2.sub("", p1.sub("", raw_html)).strip()

    def _deliver(self, req, wid, platform, txt, raw_html, partial=False):
        """把一次完整（或部分）回复落到控制台；聊天回复按需派单，审阅回复生成验收卡片。"""
        platform = platform or req.get("platform") or ""
        clean_html = self._clean_html(raw_html)
        thinking = (req.get("partial") or {}).get("thinking", "")
        if req.get("kind") == "review":
            self._complete_ai_review(req, wid, platform, txt, clean_html, partial=partial)
            self.recent_requests[req["request_id"]] = {"msg_id": None, "wid": wid, "partial": partial, "kind": "review"}
            return
        meta = {"worker_id": wid, "platform": platform, "request_id": req["request_id"]}
        if thinking:
            meta["thinking"] = thinking[-20000:]
        if partial:
            meta["partial"] = True
        if clean_html:
            meta["display_html"] = clean_html
        dispatched = False
        if req.get("auto_bridge") and not partial:
            dispatched = self._apply_dispatch(meta, txt, req.get("agent"), req)
        elif req.get("auto_bridge") and partial:
            meta["display_text"] = envelope_pattern(self.cipher).sub("", txt).strip()
        msg_id = self.add_chat("assistant", txt, meta)
        self.recent_requests[req["request_id"]] = {"msg_id": msg_id, "wid": wid, "partial": partial, "kind": "chat",
                                                   "req": req, "dispatched": dispatched}
        if len(self.recent_requests) > 200:
            for k in list(self.recent_requests)[:100]:
                self.recent_requests.pop(k, None)

    def _apply_dispatch(self, meta, txt, agent, req):
        disp, d_status, tasks, d_err = self._queue_tasks_from_reply(txt, agent, req)
        meta.update({"display_text": disp, "dispatch_status": d_status,
                     "agent_name": (tasks[0]["agent_name"] if tasks else (agent or {}).get("name", "本地 Agent"))})
        if tasks:
            first = tasks[0]
            meta.update({"task_id": first["task_id"], "task_title": first["title"], "steps_count": first["steps_count"], "tasks": tasks})
            for t in tasks:
                self.task_contexts[t["task_id"]] = {"worker_id": meta.get("worker_id"), "platform": meta.get("platform"), "agent_name": t["agent_name"]}
        if d_err:
            meta["dispatch_error"] = d_err
        return bool(tasks)

    async def _on_late_reply(self, req_id, wid, data):
        """迟到的完整回复：替换之前的部分回复，或作为附加回复展示（不会重复派单）。"""
        rec = self.recent_requests.get(req_id or "")
        txt = data.get("text", "")
        if not rec or not txt:
            return
        if rec.get("kind") == "review":
            return
        msg = self.find_message(lambda m: m.get("id") == rec.get("msg_id"))
        if rec.get("partial") and rec.get("wid") == wid and msg:
            msg["text"] = txt
            msg["meta"].pop("partial", None)
            html = self._clean_html(data.get("html") or "")
            if html:
                msg["meta"]["display_html"] = html
            req = rec.get("req") or {}
            if req.get("auto_bridge") and not rec.get("dispatched"):
                rec["dispatched"] = self._apply_dispatch(msg["meta"], txt, req.get("agent"), req)
            rec["partial"] = False
            self._persist_messages()
            self.broadcast({"type": "state_changed"})
            return
        if rec.get("wid") == wid and not rec.get("partial"):
            return  # 重复投递
        self.add_chat("assistant", txt, {"worker_id": wid, "platform": data.get("platform"), "request_id": req_id,
                                         "late": True, "display_text": envelope_pattern(self.cipher).sub("", txt).strip()})

    def _attach_rich(self, req_id, raw_html):
        html = self._clean_html(raw_html)
        if not html or not req_id:
            return
        m = self.find_message(lambda m: (m.get("meta") or {}).get("request_id") == req_id and m.get("role") in ("assistant", "bridge"))
        if m:
            m["meta"]["display_html"] = html
            self._persist_messages()
            self.broadcast({"type": "state_changed"})

    def _attach_media(self, req_id, data):
        import base64 as _b64
        images = (data.get("images") if isinstance(data, dict) else data) or []
        in_blocks = (data.get("blocks") if isinstance(data, dict) else None) or []
        clean_text = (data.get("clean_text") if isinstance(data, dict) else "") or ""
        if not req_id or (not images and not in_blocks):
            return
        m = self.find_message(lambda m: (m.get("meta") or {}).get("request_id") == req_id and m.get("role") in ("assistant", "bridge"))
        if not m:
            return
        changed = False
        if isinstance(images, list) and images:
            media_dir = self.data_dir / "media"
            media_dir.mkdir(parents=True, exist_ok=True)
            existing = list((m.get("meta") or {}).get("images") or [])
            seen_hashes = {x.get("sha") for x in existing if x.get("sha")}
            ext_map = {"image/png": "png", "image/jpeg": "jpg", "image/jpg": "jpg", "image/webp": "webp", "image/gif": "gif"}
            for idx, item in enumerate(images[:6]):
                durl = str((item or {}).get("data_url") or "")
                ext_url = str((item or {}).get("url") or "")
                raw, ext = None, "png"
                mm = re.match(r"^data:(image/[a-zA-Z0-9.+-]+);base64,(.+)$", durl, re.S)
                if mm:
                    ctype, b64s = mm.group(1).lower(), mm.group(2)
                    ext = ext_map.get(ctype, "png")
                    try:
                        raw = _b64.b64decode(b64s)
                    except Exception:
                        raw = None
                elif re.match(r"^https?://", ext_url, re.I):
                    import urllib.request as _ureq
                    try:
                        req_img = _ureq.Request(ext_url, headers={"User-Agent": "Mozilla/5.0"})
                        with _ureq.urlopen(req_img, timeout=8) as resp_img:
                            ctype = (resp_img.headers.get("Content-Type") or "image/png").split(";")[0].strip().lower()
                            if ctype.startswith("image/"):
                                ext = ext_map.get(ctype, "png")
                                raw = resp_img.read(5 * 1024 * 1024 + 1)
                    except Exception:
                        raw = None
                if not raw or len(raw) > 5 * 1024 * 1024:
                    continue
                sha = hashlib.sha256(raw).hexdigest()[:12]
                if sha in seen_hashes:
                    continue
                seen_hashes.add(sha)
                fname = f"{re.sub(r'[^a-zA-Z0-9_-]', '', str(req_id))[:24]}_{idx}_{sha}.{ext}"
                (media_dir / fname).write_bytes(raw)
                existing.append({
                    "url": f"/api/media/{fname}?token={urllib.parse.quote(self.token)}",
                    "alt": str((item or {}).get("alt") or "")[:120],
                    "width": int((item or {}).get("width") or 0),
                    "height": int((item or {}).get("height") or 0),
                    "sha": sha,
                })
                changed = True
            if changed:
                m["meta"]["images"] = existing
        if isinstance(in_blocks, list) and in_blocks:
            cur_blocks = list((m.get("meta") or {}).get("blocks") or [])
            seen_b = {hashlib.sha256(json.dumps(b, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:12] for b in cur_blocks}
            for b in in_blocks[:8]:
                if not isinstance(b, dict) or not b.get("type"):
                    continue
                bh = hashlib.sha256(json.dumps(b, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:12]
                if bh in seen_b:
                    continue
                seen_b.add(bh)
                cur_blocks.append(b)
                changed = True
            if cur_blocks:
                m["meta"]["blocks"] = cur_blocks
        if clean_text and m.get("meta", {}).get("dispatch_status") not in ("queued", "awaiting_approval"):
            if m["meta"].get("display_text") != clean_text:
                m["meta"]["display_text"] = clean_text
                changed = True
        if changed:
            self._persist_messages()
            self.broadcast({"type": "state_changed"})

    # ------------------------------------------------------------------ watchdog
    async def watchdog(self):
        while True:
            await asyncio.sleep(2)
            try:
                await self._watchdog_tick()
            except Exception as e:
                self.log_error(f"watchdog: {type(e).__name__}: {e}")

    async def _watchdog_tick(self):
        now = time.time()
        for req in list(self.pending.values()):
            if req.get("request_id") not in self.pending:
                continue
            st = req.get("state")
            wid = req.get("worker_id")
            if not st or not wid:
                continue
            # 浏览器断线：等它重连，过了宽限期再切换
            if wid not in self.workers:
                req["orphan_since"] = req.get("orphan_since") or now
                if now - req["orphan_since"] > ORPHAN_GRACE_SEC:
                    await self._failover(req, "浏览器连接已断开")
                continue
            total = now - (req.get("dispatched_at") or now)
            idle = now - (req.get("last_activity") or now)
            if req.get("kind") == "review" and now - req.get("created_ts", now) > REVIEW_CAP_SEC:
                self.pending.pop(req["request_id"], None)
                self.broadcast({"type": "stream_end", "request_id": req["request_id"]})
                self._finalize_review_fallback(req)
                continue
            if st == "dispatched":
                if total > ACK_TIMEOUT_SEC:
                    await self._failover(req, "标签页未响应派单")
                continue
            if req.get("finalizing"):
                if now - req.get("finalize_at", now) > FINALIZE_GRACE_SEC:
                    self.pending.pop(req["request_id"], None)
                    w = self.workers.get(wid)
                    if w and w.get("status") == "BUSY":
                        w["status"] = "READY"
                    self.broadcast({"type": "stream_end", "request_id": req["request_id"]})
                    self._deliver(req, wid, req.get("platform", ""), req["partial"].get("answer", ""), "", partial=True)
                continue
            if idle > IDLE_TIMEOUT_SEC or total > HARD_CAP_SEC:
                if (req.get("partial") or {}).get("answer"):
                    req["finalizing"], req["finalize_at"] = True, now
                    w = self.workers.get(wid)
                    if w and w.get("client_id") in self.clients:
                        try:
                            await self.clients[w["client_id"]].send_json({"type": "finalize_now", "request_id": req["request_id"], "tab_id": w.get("tab_id")})
                        except Exception:
                            pass
                else:
                    await self._failover(req, f"{int(idle)} 秒无任何输出")

    # ------------------------------------------------------------------ 任务中心
    def _queue_tasks_from_reply(self, text, default_agent, req=None):
        clean_display, raws, errs = parse_task_envelopes(text, self.cipher)
        if not raws and not errs:
            return text, "chat_only", [], None
        if not raws:
            return clean_display, "parse_error", [], errs[0]
        created, by_title = [], {}
        for raw in raws:
            agent = default_agent or self.get_agent()
            want = str(raw.get("agent") or "").strip()
            if want:
                agent = self.get_agent(want) if any(a.get("id") == want or a.get("name") == want for a in self.agents if a.get("enabled", True)) else agent
            t = self._create_task(raw, agent, origin={"request_id": (req or {}).get("request_id"), "from": "webai-router"})
            deps = [by_title[x] for x in (raw.get("depends_on") or []) if x in by_title]
            if deps:
                t["obj"]["depends_on"] = deps
                self.store.update(t["task_id"], task_obj=t["obj"])
            by_title[t["title"]] = t["task_id"]
            created.append({k: t[k] for k in ("task_id", "title", "agent_name", "agent_id", "steps_count", "status")})
        status = "awaiting_approval" if all(c["status"] == "awaiting_approval" for c in created) else "queued"
        names = "、".join(sorted({c["agent_name"] for c in created}))
        return (clean_display or f"已生成执行方案并派发给 {names}。"), status, created, ("；".join(errs) if errs else None)

    def _create_task(self, raw, agent, origin=None):
        kind = agent.get("type") or "watchpaths"
        target = Path(agent["target"]).expanduser() if (kind == "watchpaths" and agent.get("target")) else None
        tid = next_task_id(target, slug="webbrain" if kind == "watchpaths" else _slug(agent.get("id")),
                           prefix="G" if kind == "watchpaths" else "W", exists=lambda x: self.store.get(x) is not None)
        risk = str(raw.get("risk_level", "medium")).lower()
        risk = risk if risk in ("low", "medium", "high") else "medium"
        title = raw.get("title") or "本地协同任务"
        obj = {
            "protocol_version": "1.1", "task_id": tid, "created_at": now_iso(),
            "from": "webai-router", "to": agent.get("id", "hermes"),
            "target_agent_name": agent.get("name", "Hermes Agent"), "title": title,
            "objective": raw.get("objective", ""), "risk_level": risk, "auto_approve": risk != "high",
            "constraints": raw.get("constraints", []), "steps": raw.get("steps", []),
            "rollback_plan": raw.get("rollback_plan"),
        }
        obj = redact(obj)
        state = "awaiting_approval" if risk == "high" else "queued"
        self.store.create(obj, agent, state=state, origin=origin)
        self.store.add_log(tid, f"📝 任务创建，执行 Agent：{agent.get('name')}（{DRIVER_LABELS.get(kind, kind)}）", "system")
        self.broadcast({"type": "state_changed"})
        return {"task_id": tid, "title": title, "agent_name": agent.get("name", "本地 Agent"), "agent_id": agent.get("id"),
                "steps_count": len(obj["steps"]), "status": state, "obj": obj}

    async def scheduler(self):
        while True:
            await asyncio.sleep(1)
            try:
                await self._scheduler_tick()
            except Exception as e:
                self.log_error(f"scheduler: {type(e).__name__}: {e}\n{traceback.format_exc()}")

    async def _scheduler_tick(self):
        for d in list(self.drivers.values()):
            try:
                await d.tick()
            except Exception as e:
                self.log_error(f"driver {d.agent_id} tick: {type(e).__name__}: {e}")
        queued = sorted(self.store.list(states=("queued",), limit=200), key=lambda t: t.get("updated_ts") or 0)
        for t in queued:
            obj = t.get("task") or {}
            deps = obj.get("depends_on") or []
            if deps:
                dep_states = [(self.store.get(x) or {}).get("state") for x in deps]
                if any(s == "failed" for s in dep_states):
                    self.on_agent_failed(t["task_id"], "依赖的前置任务失败，已跳过")
                    continue
                if not all(s == "done" for s in dep_states):
                    continue
            d = self.drivers.get(t["agent_id"])
            if d is None:
                continue
            if not d.online():
                if not t.get("error"):
                    self.store.update(t["task_id"], error="执行 Agent 离线，排队等待")
                continue
            if self.store.count_active(t["agent_id"]) >= d.concurrency():
                continue
            try:
                self.store.update(t["task_id"], state="dispatched", dispatched=True, bump_attempt=True, error="")
                await d.dispatch(obj)
                self.store.add_log(t["task_id"], f"🚀 已投递给 {d.agent.get('name')}", "system")
            except Exception as e:
                self.on_agent_failed(t["task_id"], f"投递失败：{e}")
            self.broadcast({"type": "state_changed"})

    # 驱动回调 ---------------------------------------------------------------
    def on_agent_started(self, task_id):
        t = self.store.get(task_id)
        if t and t["state"] in ("queued", "dispatched"):
            self.store.update(task_id, state="running", started=True)
            self.store.add_log(task_id, "▶ 执行端已接单，开始执行", "system")
            self.broadcast({"type": "state_changed"})

    def on_agent_log(self, task_id, line, stream="stdout"):
        if not line:
            return
        self.store.add_log(task_id, line, stream)
        self.broadcast({"type": "task_log", "task_id": task_id, "line": str(line)[:4000], "stream": stream, "ts": time.time()})

    def on_agent_report(self, task_id, raw_report, extra=None):
        t = self.store.get(task_id)
        task_obj = (t or {}).get("task")
        norm = normalize_report(raw_report, task_obj)
        st = str(norm.get("status", "")).lower()
        final = "failed" if st in ("failed", "error") else ("awaiting_approval" if st == "awaiting_approval" else "done")
        self.store.update(task_id, state=final, report=norm, finished_at=norm.get("finished_at") or now_iso())
        self.store.add_log(task_id, f"📨 收到执行汇报（{norm.get('status', '?')}）", "system")
        self.broadcast({"type": "state_changed"})
        art_dir = (extra or {}).get("artifacts_dir")
        art_txt = load_artifacts_text(Path(art_dir), norm) if art_dir else ""
        if isinstance(raw_report.get("artifacts_text"), str):
            art_txt = (art_txt + "\n\n" + raw_report["artifacts_text"][:8000]).strip()
        if task_id not in self.reviewing_tasks:
            self.reviewing_tasks.add(task_id)
            asyncio.get_running_loop().create_task(self._process_new_report(task_id, norm, task_obj, art_txt, t))

    def on_agent_failed(self, task_id, error):
        t = self.store.get(task_id)
        if not t or t["state"] in ("done", "failed"):
            return
        self.store.update(task_id, state="failed", error=error, finished_at=now_iso())
        self.store.add_log(task_id, f"❌ {error}", "system")
        rep = normalize_report({"task_id": task_id, "status": "failed", "summary": error, "issues": [error]}, t.get("task"))
        self.store.update(task_id, report=rep)
        agent = next((a for a in self.agents if a.get("id") == t["agent_id"]), {})
        self.add_chat("bridge", render_fallback_markdown(rep, t.get("task")), {
            "task_id": task_id, "task_title": (t.get("task") or {}).get("title") or task_id, "agent_name": agent.get("name", t["agent_id"]),
            "created_at": t.get("created_at", ""), "finished_at": now_iso(), "review_mode": "fallback", "report": rep,
        })

    async def _process_new_report(self, tid, norm, task_obj, art_txt, trow):
        ctx = self.task_contexts.get(tid, {})
        agent = next((a for a in self.agents if a.get("id") == (trow or {}).get("agent_id")), {})
        agent_name = (task_obj or {}).get("target_agent_name") or agent.get("name") or ctx.get("agent_name") or norm.get("from") or "本地执行 Agent"
        req_id = f"rev-{int(time.time())}-{secrets.token_hex(3)}"
        req = {
            "request_id": req_id, "kind": "review", "task_id": tid,
            "task_title": (task_obj or {}).get("title") or tid, "task_obj": task_obj,
            "report": norm, "artifacts_text": art_txt, "agent_name": agent_name,
            "created_at": (task_obj or {}).get("created_at", ""), "finished_at": norm.get("finished_at") or now_iso(),
            "prompt": build_review_prompt(task_obj, norm, art_txt, agent_name),
            "preferred": ctx.get("worker_id") or ctx.get("platform"), "tried": set(),
        }
        req["created_ts"] = time.time()
        self.pending[req_id] = req
        res = await self._try_dispatch(req)
        if not res.get("ok"):
            self.reviewing_tasks.discard(tid)

    def _complete_ai_review(self, req, wid, platform, md_text, clean_html="", partial=False):
        self.reviewing_tasks.discard(req["task_id"])
        clean_md, _, _ = parse_task_envelope(md_text, self.cipher)
        body = (clean_md or md_text or "").strip() or render_fallback_markdown(req["report"], req["task_obj"], req["artifacts_text"])
        meta = {
            "task_id": req["task_id"], "task_title": req["task_title"], "agent_name": req["agent_name"],
            "created_at": req["created_at"], "finished_at": req["finished_at"], "review_mode": "ai",
            "reviewer_platform": platform, "reviewer_worker": wid, "report": req["report"], "artifacts_text": req["artifacts_text"],
            "request_id": req["request_id"],
        }
        if partial:
            meta["partial"] = True
        if clean_html:
            meta["display_html"] = clean_html
        self.add_chat("bridge", body, meta)

    def _finalize_review_fallback(self, req):
        self.reviewing_tasks.discard(req["task_id"])
        body = render_fallback_markdown(req["report"], req["task_obj"], req["artifacts_text"])
        self.add_chat("bridge", body, {
            "task_id": req["task_id"], "task_title": req["task_title"], "agent_name": req["agent_name"],
            "created_at": req["created_at"], "finished_at": req["finished_at"], "review_mode": "fallback",
            "report": req["report"], "artifacts_text": req["artifacts_text"]
        })

    def decide(self, task_id, approve):
        t = self.store.get(task_id)
        if not t or t["state"] != "awaiting_approval":
            return False, ""
        if approve:
            obj = dict(t.get("task") or {})
            obj["auto_approve"] = True
            self.store.update(task_id, state="queued", task_obj=obj)
            self.store.add_log(task_id, "✅ 已人工批准", "system")
            return True, f"✅ 已批准：{task_id}"
        self.store.update(task_id, state="failed", error="人工拒绝", finished_at=now_iso())
        d = self.drivers.get(t["agent_id"])
        root = getattr(d, "root", None)
        if d and d.kind == "watchpaths" and root:
            src = root / "tasks" / "03_awaiting_approval" / f"{task_id}.json"
            if src.exists():
                (root / "tasks" / "05_failed").mkdir(parents=True, exist_ok=True)
                src.replace(root / "tasks" / "05_failed" / src.name)
        return True, f"❌ 已拒绝：{task_id}"

    def tasks_payload(self, limit=30):
        items = []
        names = {a["id"]: a.get("name") for a in self.agents}
        for t in self.store.list(limit=limit):
            obj = t.get("task") or {}
            rep = t.get("report")
            created = t.get("created_at") or obj.get("created_at") or ""
            fin = t.get("finished_at") or ""
            t0, t1 = parse_ts(created), parse_ts(fin) if fin else (time.time() if t["state"] in ("queued", "dispatched", "running") else None)
            items.append({
                "task_id": t["task_id"], "title": t.get("title") or obj.get("title") or t["task_id"],
                "agent_id": t["agent_id"], "agent_name": obj.get("target_agent_name") or names.get(t["agent_id"]) or t["agent_id"],
                "driver": t.get("driver"), "objective": t.get("objective") or obj.get("objective", ""),
                "risk_level": t.get("risk_level"), "stage": STATE_LABEL_UI.get(t["state"], t["state"]), "state": t["state"],
                "created_at": created, "finished_at": fin, "error": t.get("error") or "",
                "duration_sec": max(0, int(t1 - t0)) if (t0 and t1) else None, "mtime": t.get("updated_ts") or 0,
                "steps": obj.get("steps", []), "depends_on": obj.get("depends_on", []), "report": rep,
            })
        prio = {"running": 0, "queued": 1, "pending": 1, "awaiting_approval": 2, "done": 3, "failed": 4}
        items.sort(key=lambda x: (prio.get(x["stage"], 9), -x["mtime"]))
        return items

    # ------------------------------------------------------------------ HTTP / WS
    async def handle_conn(self, reader, writer):
        try:
            line = await asyncio.wait_for(reader.readline(), timeout=10)
            if not line:
                writer.close()
                return
            method, raw_path = line.decode("utf-8", errors="replace").strip().split(" ")[:2]
            headers = {}
            while True:
                h = await reader.readline()
                if h in (b"\r\n", b"\n", b""):
                    break
                if b":" in h:
                    k, v = h.decode("utf-8", errors="replace").split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            parsed = urllib.parse.urlparse(raw_path)
            path, qs = parsed.path, urllib.parse.parse_qs(parsed.query)
            if headers.get("upgrade", "").lower() == "websocket" and path == "/ws":
                await self._handle_ws_conn(reader, writer, headers, qs)
                return
            if headers.get("upgrade", "").lower() == "websocket" and path == "/agent":
                await self._handle_agent_conn(reader, writer, headers, qs)
                return
            if method == "GET" and path == "/api/events":
                if (qs.get("token") or [""])[0] != self.token:
                    write_http_response(writer, 401, "application/json", b'{"error":"unauthorized"}')
                    await writer.drain(); writer.close(); return
                await self._handle_sse(writer)
                return
            clen = int(headers.get("content-length", "0"))
            body = await reader.readexactly(clen) if clen > 0 else b""
            await self._handle_http_req(writer, method, path, headers, body, qs)
        except Exception as e:
            self.log_error(f"http: {type(e).__name__}: {e}")
            try:
                writer.close()
            except Exception:
                pass

    async def _handle_ws_conn(self, reader, writer, headers, qs):
        if (qs.get("token") or [""])[0] != self.token:
            writer.write(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n")
            await writer.drain(); writer.close(); return
        raw_label = (qs.get("browser") or ["browser"])[0]
        cid = (qs.get("client_id") or [f"browser-{secrets.token_hex(2)}"])[0]
        browser_label = self.browser_label_for(cid, raw_label)   # Chrome-1 / Edge-1 / 自定义名
        await accept_ws_handshake(writer, headers)
        client = WSClient(reader, writer, cid, browser_label)
        old = self.clients.get(cid)
        if old is not None and old is not client:
            old.closed = True
        self.clients[cid] = client
        try:
            while True:
                op, pl = await client.read_message()
                if op == 0x8:
                    break
                if op == 0x1:
                    try:
                        await self.handle_ws_message(client, json.loads(pl.decode("utf-8")))
                    except Exception as e:
                        self.log_error(f"ws msg ({cid}): {type(e).__name__}: {e}\n{traceback.format_exc()}")
        except (asyncio.IncompleteReadError, ConnectionResetError):
            pass
        except Exception as e:
            self.log_error(f"ws error ({cid}): {type(e).__name__}: {e}")
        finally:
            client.closed = True
            if self.clients.get(cid) is client:
                del self.clients[cid]
                for wid in [k for k, v in self.workers.items() if v.get("client_id") == cid]:
                    del self.workers[wid]
            writer.close()
            self.broadcast({"type": "state_changed"})

    async def _handle_agent_conn(self, reader, writer, headers, qs):
        """ws 驱动：远端 wbr_agent.py 连接入口。未注册的 agent_id 自动登记为 ws 类型。"""
        if (qs.get("token") or [""])[0] != self.token:
            writer.write(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n")
            await writer.drain(); writer.close(); return
        aid = (qs.get("agent_id") or [""])[0].strip() or f"ws-{secrets.token_hex(2)}"
        await accept_ws_handshake(writer, headers)
        client = WSClient(reader, writer, aid, "agent")
        driver = None
        try:
            op, pl = await asyncio.wait_for(client.read_message(), timeout=20)
            hello = json.loads(pl.decode("utf-8")) if op == 0x1 else {}
            if not any(a.get("id") == aid for a in self.agents):
                self.agents = upsert_agent(self.agents_file, self.agents, {
                    "id": aid, "name": hello.get("name") or aid, "role": hello.get("role") or "远端执行 Agent",
                    "type": "ws", "capabilities": hello.get("capabilities") or [], "notes": hello.get("notes") or "", "enabled": True,
                })
                self.rebuild_drivers()
            driver = self.drivers.get(aid)
            if not isinstance(driver, WsDriver):
                await client.send_json({"type": "error", "error": f"agent {aid} 未启用或不是 ws 类型"})
                return
            driver.attach(client, hello)
            for rid in hello.get("running") or []:
                self.store.update(rid, lease_until=time.time() + WsDriver.LEASE_SEC)
            await client.send_json({"type": "welcome", "agent_id": aid})
            self.broadcast({"type": "state_changed"})
            while True:
                op, pl = await client.read_message()
                if op == 0x8:
                    break
                if op == 0x1:
                    try:
                        await driver.handle_message(json.loads(pl.decode("utf-8")))
                    except Exception as e:
                        self.log_error(f"agent msg ({aid}): {type(e).__name__}: {e}")
        except (asyncio.IncompleteReadError, ConnectionResetError, asyncio.TimeoutError):
            pass
        except Exception as e:
            self.log_error(f"agent ws ({aid}): {type(e).__name__}: {e}")
        finally:
            client.closed = True
            if driver is not None and isinstance(driver, WsDriver):
                driver.detach(client)
            writer.close()
            self.broadcast({"type": "state_changed"})

    async def _handle_http_req(self, writer, method, path, headers, body, qs=None):
        qs = qs or {}
        origin = headers.get("origin", "")
        if method == "GET" and path == "/":
            html = ((self.static_dir / "ui.html").read_text(encoding="utf-8")
                    .replace("__WBR_UI_TOKEN__", self.token)
                    .replace("__WBR_VERSION__", self.APP_VERSION))
            write_http_response(writer, 200, "text/html; charset=utf-8", html.encode("utf-8"), "Cache-Control: no-store\r\n")
        elif method == "GET" and path in ("/styles.css", "/app.js", "/markdown.js"):
            ctype = "text/css; charset=utf-8" if path.endswith(".css") else "application/javascript; charset=utf-8"
            write_http_response(writer, 200, ctype, (self.static_dir / path.lstrip("/")).read_bytes(), "Cache-Control: no-store\r\n")
        elif method == "GET" and path.startswith("/api/media/"):
            tok = (qs.get("token") or [""])[0] or headers.get("x-wbr-token", "")
            if tok != self.token:
                write_http_response(writer, 401, "application/json", b'{"error":"unauthorized"}')
            else:
                fname = Path(urllib.parse.unquote(path[len("/api/media/"):])).name
                fpath = (self.data_dir / "media" / fname).resolve()
                mdir = (self.data_dir / "media").resolve()
                if not fname or not str(fpath).startswith(str(mdir) + "/") or not fpath.is_file():
                    write_http_response(writer, 404, "text/plain", b"Not Found")
                else:
                    cm = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif"}
                    write_http_response(writer, 200, cm.get(fpath.suffix.lower(), "application/octet-stream"), fpath.read_bytes(), "Cache-Control: private, max-age=86400\r\n")
        elif method == "GET" and path == "/api/bootstrap":
            ext_origins = ("chrome-extension://", "moz-extension://", "extension://", "safari-web-extension://")
            local_origins = (f"http://127.0.0.1:{self.port}", f"http://localhost:{self.port}")
            if not ((not origin) or origin.startswith(ext_origins) or origin in local_origins):
                write_http_response(writer, 403, "application/json", b'{"error":"forbidden_origin"}')
            else:
                extra = f"Access-Control-Allow-Origin: {origin}\r\nVary: Origin\r\n" if origin else ""
                self._http_json(writer, {"token": self.token, "ws_url": f"ws://127.0.0.1:{self.port}/ws"}, extra)
        elif path.startswith("/api/") and headers.get("x-wbr-token") != self.token:
            write_http_response(writer, 401, "application/json", b'{"error":"unauthorized"}')
        elif method == "GET" and path == "/api/state":
            self._http_json(writer, self._build_state_payload())
        elif method == "GET" and path == "/api/task/logs":
            tid = (qs.get("task_id") or [""])[0]
            after = int((qs.get("after") or ["0"])[0] or 0)
            t = self.store.get(tid)
            self._http_json(writer, {"task": t, "logs": self.store.logs(tid, after)})
        elif method == "GET" and path == "/api/debug/errors":
            self._http_json(writer, {"errors": self.error_log[-200:]})
        elif method == "POST" and path.startswith("/api/"):
            if await self._handle_api_post(writer, path, body):
                return
        else:
            write_http_response(writer, 404, "text/plain", b"Not Found")
        await writer.drain()
        writer.close()

    def _build_state_payload(self):
        self._rebuild_visible_workers()
        live_workers = sorted(
            self.workers_view.values(),
            key=lambda w: (
                PLATFORM_ORDER.index(w.get("platform", "")) if w.get("platform", "") in PLATFORM_ORDER else 99,
                str(w.get("browser", "")),
                str(w.get("worker_id", "")),
            ),
        )
        agents = self.agents_with_status()
        default = self.get_agent()
        approvals = [{"task_id": t["task_id"], "filename": t["task_id"], "title": t.get("title") or t["task_id"],
                      "agent_name": next((a.get("name") for a in self.agents if a["id"] == t["agent_id"]), t["agent_id"])}
                     for t in self.store.list(states=("awaiting_approval",), limit=50)]
        return {
            "bridge": {"connected": any(a["_online"] for a in agents if a.get("enabled", True)),
                       "path": default.get("target") or default.get("host") or default.get("command") or "",
                       "cipher": self.cipher, "default_agent": default.get("name"),
                       "online_agents": sum(1 for a in agents if a["_online"] and a.get("enabled", True)),
                       "total_agents": sum(1 for a in agents if a.get("enabled", True))},
            "service": self.service_status(), "reviewing_count": len(self.reviewing_tasks),
            "agents": agents, "driver_types": [{"value": k, "label": DRIVER_LABELS[k]} for k in DRIVER_TYPES],
            "workers": live_workers, "worker_conflicts": [
                {"platform": k[0], "tab_id": k[1], "ext_ids": v.get("ext_ids"),
                 "hint": "同一浏览器检测到两个 WebAI Router 扩展，请停用其中一个"}
                for k, v in self.conflicts.items()],
            "pending": [
                {"request_id": r["request_id"], "kind": r.get("kind"), "worker_id": r.get("worker_id"), "state": r.get("state")}
                for r in self.pending.values()],
            "messages": self.messages[-80:], "approvals": approvals, "tasks": self.tasks_payload(),
        }

    async def _handle_api_post(self, writer, path, body):
        r = json.loads(body) if body else {}
        if path == "/api/chat":
            res = await self.dispatch_user_prompt(r.get("text", "").strip(), r.get("platform") or None, bool(r.get("auto_bridge", True)), r.get("agent_id") or None)
            self._http_json(writer, res)
        elif path == "/api/worker/toggle":
            wid = r.get("worker_id")
            w = merge = None
            # 已停用的节点不在 workers_view 里也能操作：从全量 workers 找
            for cand in list(self.workers.values()) + list(self.workers_view.values()):
                if cand.get("worker_id") == wid:
                    w = cand
                    break
            if w is None:
                self._http_json(writer, {"ok": False, "error": "worker_not_found"})
                return False
            want_disabled = bool(r.get("disabled"))
            self.set_disabled(w, want_disabled)
            # 正在生成中被关闭：不打断当前回复，等它自然结束再停用（pick_worker 已不再选它）
            busy = any(p.get("worker_id") == wid for p in self.pending.values())
            w["disabled"] = want_disabled
            w["status_label"] = WORKER_STATE_LABEL.get(w.get("status"), w.get("status"))
            self.broadcast({"type": "state_changed"})
            self._http_json(writer, {"ok": True, "worker_id": wid, "disabled": want_disabled,
                                     "busy": busy,
                                     "note": "当前回复将自然结束，之后不再参与轮询" if (busy and want_disabled) else ""})
        elif path == "/api/worker/reset":
            wid = r.get("worker_id")
            self.cooldowns.pop(wid, None)
            if wid in self.workers:
                self.workers[wid]["status"], self.workers[wid]["cooldown_until"] = "READY", 0
            self._http_json(writer, {"ok": True})
        elif path == "/api/tab/focus":
            w = self.workers.get(r.get("worker_id"))
            if w and w.get("client_id") in self.clients:
                await self.clients[w["client_id"]].send_json({"type": "focus_tab", "tab_id": w["tab_id"]})
            self._http_json(writer, {"ok": True})
        elif path == "/api/approval":
            ok, msg = self.decide(r.get("task_id") or r.get("filename", "").replace(".json", ""), bool(r.get("approve")))
            if ok and msg:
                self.add_chat("system", msg)
            self._http_json(writer, {"ok": ok})
        elif path == "/api/task/cancel":
            tid = r.get("task_id")
            t = self.store.get(tid)
            if t and t["state"] in ("queued", "dispatched", "running", "awaiting_approval"):
                d = self.drivers.get(t["agent_id"])
                if d:
                    await d.cancel(tid)
                self.on_agent_failed(tid, "已在控制台取消")
            self._http_json(writer, {"ok": True})
        elif path == "/api/task/retry":
            tid = r.get("task_id")
            t = self.store.get(tid)
            if t and t["state"] == "failed":
                self.store.update(tid, state="queued", error="")
                self.store.add_log(tid, "↻ 手动重试", "system")
            self._http_json(writer, {"ok": True})
        elif path == "/api/agents/save":
            self.agents = upsert_agent(self.agents_file, self.agents, r)
            self.rebuild_drivers()
            self._http_json(writer, {"ok": True, "agents": self.agents_with_status()})
        elif path == "/api/agents/test":
            info = await self._test_agent(r)
            self._http_json(writer, info)
        elif path == "/api/agents/delete":
            aid = r.get("id")
            kept = [a for a in self.agents if a.get("id") != aid] or self.agents
            if kept and not any(a.get("is_default") for a in kept):
                kept[0]["is_default"] = True
            save_agents(self.agents_file, kept)
            self.agents = kept
            self.rebuild_drivers()
            self._http_json(writer, {"ok": True, "agents": self.agents_with_status()})
        elif path == "/api/service/autostart":
            ok, msg = set_launchd_autostart(bool(r.get("enabled")), __file__, self.port, self.bridge_dir, self.data_dir)
            self._http_json(writer, {"ok": ok, "message": msg, "service": self.service_status()})
        elif path in ("/api/service/restart", "/api/service/stop"):
            self._http_json(writer, {"ok": True})
            await writer.drain(); writer.close()
            if path.endswith("restart"):
                asyncio.get_running_loop().call_later(0.4, lambda: os.execv(sys.executable, [sys.executable] + sys.argv))
            else:
                asyncio.get_running_loop().call_later(0.4, lambda: os._exit(0))
            return True
        else:
            write_http_response(writer, 404, "text/plain", b"Not Found")
        return False

    async def _test_agent(self, r):
        """测试连接：支持「按已保存的 id 测」和「传表单临时配置测」（未保存也能测）。

        返回统一结构：{ok, kind, reason, model_id, latency_ms, detail, models, reply_preview}
        """
        body = dict(r or {})
        aid = (body.pop("id", "") or "").strip()
        saved = next((a for a in self.agents if a.get("id") == aid), None) if aid else None
        # 表单字段即 overrides；没有 id 时当作新配置直接测
        overrides = {k: v for k, v in body.items() if v not in ("", None)}
        merged = dict(saved or {})
        merged.update(overrides)
        merged.setdefault("type", "hermes-api")
        merged.setdefault("id", aid or f"probe-{secrets.token_hex(3)}")
        try:
            driver = make_driver(merged, self)
            fn = driver.test_connection
            if inspect.iscoroutinefunction(fn):
                res = await fn(overrides=overrides)
            else:
                # 同步驱动（hermes-api / cli / ssh）是阻塞 I/O，丢线程池，别卡住事件循环
                res = await asyncio.get_running_loop().run_in_executor(
                    None, lambda: fn(overrides=overrides))
        except Exception as e:
            return {"ok": False, "kind": "http_error", "reason": f"{type(e).__name__}: {e}",
                    "model_id": merged.get("model") or "", "latency_ms": 0, "detail": "", "models": []}
        # 补上「这个 Agent 在哪」：本机显示本机，远端显示服务端主机名或 host:port
        res["location"] = self._agent_location(merged, res)
        res["type"] = merged.get("type")
        res["name"] = merged.get("name") or merged.get("id")
        return res

    def _agent_location(self, agent, probe_result=None):
        """动态定位 Hermes 所在位置：不写死任何设备名。

        本机 → 本机 hostname；远端 → 优先用服务端返回的 hostname，没有就退回 host:port。
        """
        import socket
        t = agent.get("type") or ""
        hostname = ""
        try:
            hostname = socket.gethostname().split(".")[0]
        except Exception:
            hostname = "localhost"
        if t in ("cli",):
            return f"本机 · {hostname}"
        if t in ("watchpaths", "file"):
            return f"本机目录 · {agent.get('target') or ''}"
        if t == "ws":
            d = self.drivers.get(agent.get("id") or "")
            info = getattr(d, "info", {}) or {}
            return info.get("hostname") or f"远端 · {agent.get('id')}"
        if t == "ssh":
            return f"远端 · {agent.get('host') or ''}"
        if t in ("hermes-api",):
            base = agent.get("base_url") or ""
            remote_host = ""
            try:
                remote_host = (probe_result or {}).get("health", {}).get("hostname") or \
                              (probe_result or {}).get("health", {}).get("host") or ""
            except Exception:
                remote_host = ""
            if remote_host:
                return f"远端 · {remote_host}"
            u = urllib.parse.urlparse(base) if base else None
            if not u or not u.hostname:
                return "未配置地址"
            if u.hostname in ("127.0.0.1", "localhost", "::1"):
                return f"本机 · {hostname}"
            return f"远端 · {u.hostname}:{u.port or 80}"
        if t == "dsh":
            return f"本机 · {hostname}"
        return f"{t} · {hostname}"

    APP_VERSION = "2.1.2"

    def service_status(self):
        return {
            "pid": os.getpid(), "port": self.port, "uptime_sec": int(time.time() - self.started_at),
            "autostart": plist_path().exists(), "plist_path": str(plist_path()), "data_dir": str(self.data_dir),
            "version": self.APP_VERSION, "script_path": str(Path(__file__).resolve()),
        }

    def _http_json(self, w, obj, extra_hdrs=""):
        write_http_response(w, 200, "application/json; charset=utf-8", json.dumps(obj, ensure_ascii=False, default=str).encode(), extra_hdrs)


def _import_old_history(data_dir):
    """首次以新数据目录启动时，导入旧版的对话历史（只读旧文件）。"""
    new_f = Path(data_dir) / "messages.json"
    old_f = Path(os.environ.get("WEBAI_IMPORT_HISTORY", "")) if os.environ.get("WEBAI_IMPORT_HISTORY") else None
    # WebAI Router 与旧版完全解耦：默认不导入任何旧数据；需要时显式设置 WEBAI_IMPORT_HISTORY=<旧 messages.json>
    if old_f and not new_f.exists() and old_f.exists() and old_f.resolve() != new_f.resolve():
        try:
            new_f.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(old_f, new_f)
        except Exception:
            pass


async def main():
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=int(os.environ.get("WEBAI_PORT", "18865")))
    p.add_argument("--bridge-dir", default=os.environ.get("WEBAI_BRIDGE_DIR", ""),
                   help="可选：默认 Hermes（WatchPaths 驱动）的协议桥目录，仅用于初始化 Agent 注册表")
    p.add_argument("--data-dir", default=os.environ.get("WEBAI_DATA_DIR", str(Path.home() / ".webai-router")))
    a = p.parse_args()
    data_dir = Path(a.data_dir).expanduser()
    _import_old_history(data_dir)
    tok = load_or_create_token(data_dir)
    bdir = Path(a.bridge_dir).expanduser() if a.bridge_dir else None
    r = BrainRouter(tok, bdir, Path(__file__).parent, port=a.port, data_dir=data_dir)
    srv = await asyncio.start_server(r.handle_conn, "127.0.0.1", a.port, limit=16 * 1024 * 1024)
    print(f"Console: http://127.0.0.1:{a.port}\nWS URL : ws://127.0.0.1:{a.port}/ws\nAgent  : ws://127.0.0.1:{a.port}/agent\nData   : {data_dir}", flush=True)
    asyncio.create_task(r.scheduler())
    asyncio.create_task(r.watchdog())
    async with srv:
        await srv.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
