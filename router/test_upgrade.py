#!/usr/bin/env python3
"""本次升级新增的单元测试：账号指纹去重 / 双扩展冲突 / 节点启停与轮询排除 /
测试连接深度归因 / 开源零硬编码检查。"""
import asyncio
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROUTER_DIR = Path(__file__).resolve().parent
ROOT = ROUTER_DIR.parent
sys.path.insert(0, str(ROUTER_DIR))

import attribution  # noqa: E402


# --------------------------------------------------------------------------- 归因解析
class TestAttribution(unittest.TestCase):
    def test_ok(self):
        r = attribution.classify(status=200, content="OK", model_id="deepseek-v4")
        self.assertTrue(r["ok"])
        self.assertEqual(r["kind"], "ok")
        self.assertEqual(r["model_id"], "deepseek-v4")

    def test_rate_limited(self):
        r = attribution.classify(status=429, body='{"error":{"message":"too many requests"}}')
        self.assertFalse(r["ok"])
        self.assertEqual(r["kind"], "rate_limited")
        self.assertIn("429", r["reason"])

    def test_quota_402(self):
        r = attribution.classify(status=402, body='{"error":{"message":"insufficient_quota"}}')
        self.assertEqual(r["kind"], "quota_exhausted")
        self.assertIn("额度", r["reason"])

    def test_quota_by_body_without_status(self):
        # 有些网关 200 却在 body 里报额度，归因也要认出来
        r = attribution.classify(sse_error="insufficient quota: 余额不足", model_id="m")
        self.assertEqual(r["kind"], "quota_exhausted")

    def test_auth(self):
        for st in (401, 403):
            r = attribution.classify(status=st, body='{"error":{"message":"invalid api key"}}')
            self.assertEqual(r["kind"], "auth_failed")
            self.assertIn("鉴权", r["reason"])

    def test_no_model_with_available_list(self):
        models = [{"id": "deepseek-v4-flash"}, {"id": "glm-5"}]
        r = attribution.classify(status=404, body='{"error":{"message":"model not found"}}', models=models)
        self.assertEqual(r["kind"], "no_model")
        self.assertIn("deepseek-v4-flash", r["reason"])
        self.assertIn("可用模型", r["reason"])

    def test_no_model_by_sse(self):
        r = attribution.classify(sse_error="model does not exist: gpt-x", models=[{"id": "a"}])
        self.assertEqual(r["kind"], "no_model")

    def test_empty_output(self):
        r = attribution.classify(status=200, content="   ", model_id="m")
        self.assertEqual(r["kind"], "empty_output")
        self.assertIn("没有返回任何内容", r["reason"])

    def test_unreachable(self):
        r = attribution.classify(exception=ConnectionRefusedError("Connection refused"))
        self.assertEqual(r["kind"], "unreachable")
        self.assertIn("不可达", r["reason"])

    def test_timeout_is_unreachable(self):
        r = attribution.classify(exception=TimeoutError("timed out"))
        self.assertEqual(r["kind"], "unreachable")

    def test_http_error_fallback(self):
        r = attribution.classify(status=500, body='{"error":"boom"}')
        self.assertEqual(r["kind"], "http_error")
        self.assertIn("500", r["reason"])

    def test_body_message_extraction(self):
        self.assertIn("invalid", attribution._body_message('{"error":{"message":"invalid key"}}'))
        self.assertIn("boom", attribution._body_message('{"errors":["boom"]}'))
        self.assertTrue(attribution._body_message("plain text error"))

    def test_extract_sse_error(self):
        sse = 'event: assistant.delta\ndata: {"delta":"hi"}\n\nevent: error\ndata: {"error":{"message":"量不足"}}\n\n'
        self.assertIn("量不足", attribution.extract_sse_error(sse))
        self.assertEqual(attribution.extract_sse_error('data: {"type":"assistant.delta"}'), "")

    def test_parse_models_payload(self):
        self.assertEqual(len(attribution.parse_models_payload({"data": [{"id": "a"}]})), 1)
        self.assertEqual(len(attribution.parse_models_payload({"models": ["b"]})), 1)
        self.assertEqual(len(attribution.parse_models_payload(["c"])), 1)
        self.assertEqual(attribution.parse_models_payload(None), [])


# --------------------------------------------------------------------------- Router 去重 / 启停
from test_v2 import mk_router  # noqa: E402


class TestWorkerDedupe(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.router = mk_router(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def _w(self, **kw):
        base = {"worker_id": "w1", "client_id": "c1", "platform": "gemini", "tab_id": 1,
                "status": "READY", "browser": "Chrome-1", "account_fp": "", "ext_id": "e1",
                "url": "https://gemini.google.com/app", "last_seen": 1.0}
        base.update(kw)
        base.setdefault("worker_id", f"{base['client_id']}:{base['platform']}:{base['tab_id']}")
        return base

    def test_same_account_collapses_to_one(self):
        ws = [self._w(worker_id="a", tab_id=1, account_fp="FP1"),
              self._w(worker_id="b", tab_id=2, account_fp="FP1")]
        kept = self.router.dedupe_workers(ws)
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["account_fp"], "FP1")

    def test_different_accounts_all_kept(self):
        ws = [self._w(worker_id="a", tab_id=1, account_fp="FP1"),
              self._w(worker_id="b", tab_id=2, account_fp="FP2")]
        self.assertEqual(len(self.router.dedupe_workers(ws)), 2)

    def test_same_account_busy_wins(self):
        ws = [self._w(worker_id="a", tab_id=1, account_fp="FP1", status="READY"),
              self._w(worker_id="b", tab_id=2, account_fp="FP1", status="BUSY")]
        kept = self.router.dedupe_workers(ws)
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["worker_id"], "b")

    def test_dual_extension_conflict(self):
        ws = [self._w(worker_id="a", ext_id="extA", client_id="c1"),
              self._w(worker_id="b", ext_id="extB", client_id="c1")]
        kept = self.router.dedupe_workers(ws)
        self.assertEqual(len(kept), 1)
        self.assertIn("conflict", kept[0])
        self.assertIn("请停用其中一个", kept[0]["conflict"]["hint"])

    def test_same_browser_tabs_merge_without_fp(self):
        """同浏览器（同 client_id）开两个 Gemini 标签、又都没取到指纹 → 只显示 1 个。"""
        ws = [self._w(worker_id="a", client_id="c1", tab_id=1),
              self._w(worker_id="b", client_id="c1", tab_id=2)]
        self.assertEqual(len(self.router.dedupe_workers(ws)), 1)

    def test_google_account_slots_stay_separate(self):
        """同浏览器的 /u/0 与 /u/1 是两个不同账号 → 各自保留。"""
        ws = [self._w(worker_id="a", client_id="c1", tab_id=1, url="https://gemini.google.com/u/0/app"),
              self._w(worker_id="b", client_id="c1", tab_id=2, url="https://gemini.google.com/u/1/app")]
        self.assertEqual(len(self.router.dedupe_workers(ws)), 2)

    def test_different_browsers_never_deduped(self):
        ws = [self._w(worker_id="a", client_id="c1", ext_id="e1"),
              self._w(worker_id="b", client_id="c2", ext_id="e2")]
        self.assertEqual(len(self.router.dedupe_workers(ws)), 2)

    def test_same_tab_no_url_no_fp_different_ext_same_client(self):
        ws = [self._w(worker_id="a", ext_id="e1"), self._w(worker_id="b", ext_id="e1")]
        # 同一个扩展重复上报同一标签 → 只留一条，但不算冲突
        kept = self.router.dedupe_workers(ws)
        self.assertEqual(len(kept), 1)
        self.assertNotIn("conflict", kept[0])


class TestWorkerToggle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.router = mk_router(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def _mk(self, **kw):
        w = {"worker_id": "c1:gemini:1", "client_id": "c1", "platform": "gemini", "tab_id": 1,
             "status": "READY", "account_fp": "", "browser": "Chrome-1"}
        w.update(kw)
        return w

    def test_toggle_persists_and_excludes_from_pick(self):
        w = self._mk(account_fp="FPX")
        self.router.workers = {w["worker_id"]: w}
        self.router.clients = {"c1": object()}
        self.assertIsNotNone(self.router.pick_worker())

        self.router.set_disabled(w, True)
        self.assertIsNone(self.router.pick_worker(), "停用后 pick_worker 必须跳过")

        # 落盘 → 新实例读回仍然停用
        r2 = mk_router(Path(self.tmp.name))
        self.assertIn("fp:gemini:FPX", r2.disabled_keys)

        # 重新启用 → 立刻回到轮询
        self.router.set_disabled(w, False)
        self.assertIsNotNone(self.router.pick_worker())

    def test_disable_key_uses_fp_then_tab(self):
        self.assertEqual(self.router.worker_key(self._mk(account_fp="ABC")), "fp:gemini:ABC")
        self.assertEqual(self.router.worker_key(self._mk()), "tab:c1:gemini:1")

    def test_disabled_survives_tab_change(self):
        """同账号换个标签页（tab_id 变）仍应保持停用 —— 这正是用 account_fp 而不是 tab 的原因。"""
        w1 = self._mk(account_fp="FPZ", tab_id=1)
        self.router.set_disabled(w1, True)
        w2 = self._mk(account_fp="FPZ", tab_id=9, worker_id="c1:gemini:9")
        self.assertTrue(self.router.is_disabled(w2))


class TestBrowserLabel(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.router = mk_router(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_increment_per_browser(self):
        """紧凑编号：只有**在线**的同系 client 参与 1..N（离线不占号）。"""
        r = self.router
        r.clients["c1"] = object()
        self.assertEqual(r.browser_label_for("c1", "Chrome"), "Chrome-1")
        r.clients["c2"] = object()
        self.assertEqual(r.browser_label_for("c2", "Chrome"), "Chrome-2")
        self.assertEqual(r.browser_label_for("c1", "Chrome"), "Chrome-1")   # 重连稳定
        r.clients["e1"] = object()
        self.assertEqual(r.browser_label_for("e1", "Edge"), "Edge-1")
        r.clients["a1"] = object()
        self.assertEqual(r.browser_label_for("a1", "Arc"), "Arc-1")
        self.assertEqual(r.browser_label_for("x1", "我的主力机"), "我的主力机")  # 自定义名保留

    def test_offline_label_does_not_occupy_number(self):
        """旧测试 Profile 断开后不该把号段顶到 Chrome-7。"""
        r = self.router
        for i in range(1, 7):
            r.clients[f"old{i}"] = object()
            r.browser_label_for(f"old{i}", "Chrome")
        self.assertEqual(r.browser_labels["old6"], "Chrome-6")
        for i in range(2, 7):
            del r.clients[f"old{i}"]
        r.relabel_browsers()
        self.assertEqual(r.browser_labels.get("old1"), "Chrome-1")
        self.assertNotIn("old6", r.browser_labels)          # 离线自动名直接丢弃，不占号
        r.clients["new"] = object()
        self.assertEqual(r.browser_label_for("new", "Chrome"), "Chrome-2")

    def test_custom_name_survives_offline(self):
        r = self.router
        r.clients["x1"] = object()
        self.assertEqual(r.browser_label_for("x1", "我的主力机"), "我的主力机")
        del r.clients["x1"]
        r.relabel_browsers()
        self.assertEqual(r.browser_labels.get("x1"), "我的主力机")   # 自定义名不被清理

    def test_persisted(self):
        self.router.browser_label_for("c1", "Chrome")
        r2 = mk_router(Path(self.tmp.name))
        self.assertEqual(r2.browser_labels.get("c1"), "Chrome-1")


# --------------------------------------------------------------------------- 零硬编码
class TestOpenSourceHygiene(unittest.TestCase):
    """开源红线：代码/注释/默认配置里不得残留个人内网 IP、个人设备名、个人用户名路径。"""

    PATTERNS = [
        (r"192\.168\.\d+\.\d+", "个人内网 IP"),
        (r"\bMacBook\b", "个人设备名 MacBook"),
        (r"\bMac mini\b", "个人设备名 Mac mini"),
        (r"/Users/hua/", "个人用户名路径"),
        (r"\bhuayu\b", "个人用户名"),
        (r"\bdebian-01\b", "个人内网主机名"),
        (r"/Users/huayu", "个人用户名路径"),
    ]
    FILES = ["router/router.py", "router/bridge_service.py", "router/drivers.py",
             "router/drivers_ext.py", "router/app.js", "router/ui.html", "router/styles.css",
             "router/store.py", "router/ws_transport.py", "router/attribution.py",
             "agent/wbr_agent.py", "README.md", "AGENT_PROTOCOL.md",
             "extension/popup.html", "extension/popup.js", "extension/background.js",
             "extension/content.js", "extension/adapters.js", "extension/net_hook.js",
             "extension/manifest.json"]

    def test_no_personal_hardcoding(self):
        bad = []
        for rel in self.FILES:
            p = ROOT / rel
            if not p.exists():
                continue
            text = p.read_text(encoding="utf-8", errors="replace")
            for pat, why in self.PATTERNS:
                for m in re.finditer(pat, text):
                    line_no = text[:m.start()].count("\n") + 1
                    bad.append(f"{rel}:{line_no} {why} → {m.group(0)}")
        self.assertEqual(bad, [], "发现个人硬编码残留：\n" + "\n".join(bad))

    def test_brand_unified(self):
        bad = []
        for rel in self.FILES + ["router/markdown.js"]:
            p = ROOT / rel
            if not p.exists():
                continue
            text = p.read_text(encoding="utf-8", errors="replace")
            for pat in ("Web Brain Router", "WebBrain"):
                if pat in text:
                    bad.append(f"{rel}: {pat}")
        self.assertEqual(bad, [], "品牌名未统一：\n" + "\n".join(bad))

    def test_default_agents_have_empty_caps(self):
        from bridge_service import default_agents
        for a in default_agents(None):
            self.assertEqual(a.get("capabilities"), [], f"{a.get('id')} 不应预填能力标签")
            self.assertEqual(a.get("notes"), "", f"{a.get('id')} 不应预填备注")
            self.assertNotIn("MacBook", a.get("role", ""))
            self.assertNotIn("Mac mini", a.get("role", ""))
        names = [a["name"] for a in default_agents(None)]
        self.assertIn("Hermes", names)

    def test_launchagent_label_generic(self):
        from bridge_service import plist_path
        self.assertIn("com.webai.router", str(plist_path()))
        # plist 路径含运行时家目录（谁跑就是谁的用户名），要测的是源码里没写死
        src = (ROOT / "router/bridge_service.py").read_text(encoding="utf-8")
        self.assertIn('Path.home() / "Library"', src)
        self.assertNotIn("com.huayu", src)

    def test_account_fp_is_hashed_not_raw(self):
        """扩展必须本地 SHA-256 后只上报前缀，不能把原始账号标识发给 Router。"""
        js = (ROOT / "extension/adapters.js").read_text(encoding="utf-8")
        self.assertIn("crypto.subtle.digest(\"SHA-256\"", js)
        self.assertIn("hex.slice(0, 16)", js)
        bg = (ROOT / "extension/background.js").read_text(encoding="utf-8")
        # 上报的是 account_fp 字段，不是裸账号
        self.assertIn("account_fp", bg)
        self.assertNotIn("account_raw", bg)


if __name__ == "__main__":
    unittest.main(verbosity=2)

# --------------------------------------------------------------------------- MAIN World 账号采集
class TestMainWorldAccount(unittest.TestCase):
    """隔离世界读不到页面全局 —— 这是 account_fp 一直为空、同账号去重不生效的根因。"""

    def test_net_hook_reads_stable_gemini_id(self):
        js = (ROOT / "extension/net_hook.js").read_text(encoding="utf-8")
        self.assertIn('"WIZ_global_data.oPEP7c"', js)
        self.assertNotIn('"WIZ_global_data.SNlM0e"', js, "易变字段已弃用，不应再读")

    def test_net_hook_intercepts_identity_apis(self):
        # 源码里的正则带反斜杠转义，比较前先去掉
        js = (ROOT / "extension/net_hook.js").read_text(encoding="utf-8").replace("\\", "")
        for u in ("/api/auth/session", "/backend-api/me", "/api/auth/current_account",
                  "/api/v0/users/current", "/i/api/1.1/account/settings"):
            self.assertIn(u, js, f"未接入身份接口 {u}")

    def test_content_hashes_locally_and_sends_fp_only(self):
        js = (ROOT / "extension/content.js").read_text(encoding="utf-8")
        self.assertIn('crypto.subtle.digest("SHA-256"', js)
        self.assertIn("TAB_ACCOUNT_FP", js)
        self.assertIn("slice(0, 16)", js)
        self.assertNotIn("account_raw", js, "不得上报明文账号")

    def test_account_identity_not_dropped_when_idle(self):
        """account_identity 必须早于同一个监听器里的 `!R` 守卫，否则空闲时收不到账号。"""
        js = (ROOT / "extension/content.js").read_text(encoding="utf-8")
        start = js.index('ev.data.source !== "wbr-net"')
        seg = js[start:start + 400]
        self.assertLess(seg.index('event === "account_identity"'), seg.index("if (!R) return;"))

    def test_aria_label_email_and_avatar_fallback(self):
        js = (ROOT / "extension/adapters.js").read_text(encoding="utf-8")
        self.assertIn('aria-label*="Google 账号"', js)
        self.assertIn('aria-label*="Google 帐号"', js)
        self.assertIn("EMAIL_RE", js)
        self.assertIn('img[data-ogsr-fb]', js)

    def test_background_defines_refresh_assigned_label(self):
        """回归：之前只调用没定义 → 运行时 ReferenceError，编号回传静默失效。"""
        js = (ROOT / "extension/background.js").read_text(encoding="utf-8")
        self.assertIn("async function refreshAssignedLabel(", js)
        self.assertIn("TAB_ACCOUNT_FP", js)


# --------------------------------------------------------------------------- DSH 探活
class TestDshProbe(unittest.TestCase):
    def test_test_connection_is_coroutine(self):
        """同步版在 Router 事件循环里会抛 Cannot run the event loop while another loop is running。"""
        import inspect as _i
        from drivers_ext import DshAcpDriver
        self.assertTrue(_i.iscoroutinefunction(DshAcpDriver.test_connection))

    def test_missing_binary_reports_unreachable(self):
        import asyncio
        from drivers_ext import DshAcpDriver
        d = DshAcpDriver({"id": "dsh", "type": "dsh", "dsh_bin": "/nonexistent/dsh"}, None)
        r = asyncio.run(d.test_connection())
        self.assertFalse(r["ok"])
        self.assertEqual(r["kind"], "unreachable")

    def test_model_from_session_config_options(self):
        from drivers_ext import DshAcpDriver
        # ① ACP 真实形态：id=model + currentValue 是 JSON 编码的 ["provider","model"]
        real = {"sessionId": "s1", "configOptions": [
            {"id": "model", "category": "model", "type": "select",
             "currentValue": '["workbuddy","sn-deepseek-v4-1-flash-1017"]'},
        ]}
        self.assertEqual(DshAcpDriver._model_from_session(real), "workbuddy/sn-deepseek-v4-1-flash-1017")
        # ② 数组形态 / ③ 字符串形态 / ④ 空
        self.assertEqual(DshAcpDriver._model_from_session(
            {"configOptions": [{"configId": "model", "currentValue": ["a", "b"]}]}), "a/b")
        self.assertEqual(DshAcpDriver._model_from_session(
            {"configOptions": [{"configId": "model", "currentValue": "plain-model"}]}), "plain-model")
        self.assertEqual(DshAcpDriver._model_from_session({}), "")
        # 非 model 的配置项不能误取
        self.assertEqual(DshAcpDriver._model_from_session(
            {"configOptions": [{"id": "approval", "currentValue": "auto"}]}), "")

    def test_acp_client_has_close(self):
        from drivers_ext import AcpClient
        self.assertTrue(hasattr(AcpClient, "close"))


# --------------------------------------------------------------------------- 右栏胶囊
class TestSidebarPill(unittest.TestCase):
    def test_old_badge_removed(self):
        html = (ROOT / "router/ui.html").read_text(encoding="utf-8")
        self.assertNotIn('id="activeAgentBadge"', html)
        self.assertIn('id="agentPipelineSub"', html)
        self.assertIn("pipeline-pill", html)

    def test_pill_has_no_truncation(self):
        css = (ROOT / "router/styles.css").read_text(encoding="utf-8")
        self.assertIn(".brand-sub.pipeline-pill", css)
        self.assertNotIn(".agent-live-pill", css)

    def test_pill_strips_trailing_parens(self):
        """「Hermes（MacBook）」→「Hermes」，否则胶囊里全是括号备注。"""
        js = (ROOT / "router/app.js").read_text(encoding="utf-8")
        self.assertIn("[（(][^）)]*[）)]", js)
        self.assertNotIn('el("activeAgentBadge")', js)
