const EXT_VERSION = "2.1.2";
const AI_URLS = [
  "https://gemini.google.com/*",
  "https://chatgpt.com/*",
  "https://chat.openai.com/*",
  "https://claude.ai/*",
  "https://grok.com/*",
  "https://x.com/i/grok*",
  "https://chat.deepseek.com/*"
];
const registeredTabs = new Map();
let wsConnected = false, configLoaded = false;
let extConfig = { wsUrl: "ws://127.0.0.1:18865/ws", token: "", browserTag: "", clientId: "",
                  extId: (chrome.runtime && chrome.runtime.id) || "" };

function detectBrowserName() {
  const brands = (navigator.userAgentData?.brands || []).map((b) => String(b.brand || ""));
  const joined = brands.join(" ");
  const ua = navigator.userAgent || "";
  if (joined.includes("Microsoft Edge") || ua.includes("Edg/")) return "Edge";
  if (joined.includes("Brave")) return "Brave";
  if (joined.includes("Opera") || ua.includes("OPR/")) return "Opera";
  if (joined.includes("Vivaldi") || ua.includes("Vivaldi/")) return "Vivaldi";
  if (ua.includes("Arc/")) return "Arc";
  if (joined.includes("Google Chrome") || ua.includes("Chrome/")) return "Chrome";
  return "Chromium";
}

function makeClientId(browserName) {
  const slug = browserName.toLowerCase().replace(/[^a-z0-9]/g, "") || "browser";
  return `${slug}-${Math.random().toString(16).slice(2, 8)}`;
}

async function ensureConfigLoaded() {
  if (configLoaded && extConfig.clientId && extConfig.browserTag) return extConfig;
  const s = await chrome.storage.local.get(["wsUrl", "token", "browserTag", "clientId"]);
  const defBrowser = detectBrowserName();
  const clientId = s.clientId || makeClientId(defBrowser);
  const browserTag = s.browserTag || defBrowser;
  if (!s.clientId || !s.browserTag) {
    await chrome.storage.local.set({ clientId, browserTag });
  }
  extConfig = { wsUrl: s.wsUrl || "ws://127.0.0.1:18865/ws", token: s.token || "", browserTag, clientId };
  configLoaded = true;
  return extConfig;
}

async function autoBootstrapToken(force = false) {
  await ensureConfigLoaded();
  if (extConfig.token && !force) return extConfig.token;
  try {
    const u = new URL(extConfig.wsUrl);
    const res = await fetch(`http://${u.host}/api/bootstrap`, { cache: "no-store" });
    if (res.ok) {
      const d = await res.json();
      if (d?.token) {
        extConfig.token = d.token;
        await chrome.storage.local.set({ token: d.token });
      }
    }
  } catch (_) {}
  return extConfig.token;
}

async function ensureOffscreen() {
  const ctx = await chrome.runtime.getContexts({ contextTypes: ["OFFSCREEN_DOCUMENT"] });
  if (!ctx.length) {
    await chrome.offscreen.createDocument({
      url: "offscreen.html",
      reasons: ["DOM_SCRAPING"],
      justification: "Keep local WebSocket alive."
    });
  }
}

// 发件统一走 offscreen 的可靠队列（断线期间缓存，重连后补发）
function sendWs(payload) {
  chrome.runtime.sendMessage({ type: "WS_SEND", payload }).catch((e) => extLog(`sendWs failed: ${e?.message || e}`));
}

// 扩展内环形日志：替代原来到处吞错误的 catch(() => {})，popup 可查看，并批量上报 Router
const extLogs = [];
let logFlushTimer = null;
function extLog(line) {
  const ts = new Date().toISOString().slice(11, 19);
  extLogs.push(`${ts} ${line}`);
  if (extLogs.length > 200) extLogs.splice(0, extLogs.length - 200);
  chrome.storage.local.set({ wbr_logs: extLogs.slice(-200) }).catch(() => {});
  if (!logFlushTimer) {
    logFlushTimer = setTimeout(() => {
      logFlushTimer = null;
      chrome.runtime.sendMessage({ type: "WS_SEND", payload: { type: "client_log", lines: extLogs.slice(-20) } }).catch(() => {});
    }, 3000);
  }
}
chrome.storage.local.get(["wbr_logs"]).then((s) => { if (Array.isArray(s.wbr_logs)) extLogs.push(...s.wbr_logs.slice(-200)); }).catch(() => {});

/** Router 给每个 client_id 分配稳定编号（Chrome-1 / Edge-1…）；拉一次 state 把分配结果取回来。 */
async function refreshAssignedLabel() {
  await ensureConfigLoaded();
  try {
    const u = new URL(extConfig.wsUrl);
    const r = await fetch(`http://${u.host}/api/state`, { headers: { "X-WBR-Token": extConfig.token }, cache: "no-store" });
    if (!r.ok) return;
    const d = await r.json();
    const mine = (d.workers || []).find((w) => w.client_id === extConfig.clientId && w.browser);
    if (mine && mine.browser && mine.browser !== extConfig.browserTag) {
      const prev = extConfig.browserTag;
      extConfig.browserTag = mine.browser;
      await chrome.storage.local.set({ browserTag: mine.browser });
      extLog(`browser label: ${prev || "(空)"} → ${mine.browser}`);
      syncTabsToRouter();
    }
  } catch (_) {}
}

async function syncTabsToRouter() {
  await ensureConfigLoaded();
  const workers = Array.from(registeredTabs.entries()).map(([tabId, info]) => ({
    worker_id: `${extConfig.clientId}:${info.platform}:${tabId}`,
    tab_id: tabId,
    window_id: info.windowId ?? null,
    ext_id: extConfig.extId || "",
    url: info.url || "",
    account_fp: info.account_fp || "",
    client_id: extConfig.clientId,
    browser: extConfig.browserTag,
    platform: info.platform,
    title: info.title || info.platform,
    status: info.status || "READY"
  }));
  sendWs({ type: "register_workers", client_id: extConfig.clientId, browser: extConfig.browserTag, workers });
}

function detectPlatform(url) {
  if (!url) return null;
  if (url.includes("gemini.google.com")) return "gemini";
  if (url.includes("chatgpt.com") || url.includes("chat.openai.com")) return "chatgpt";
  if (url.includes("claude.ai")) return "claude";
  if (url.includes("grok.com") || url.includes("x.com/i/grok")) return "grok";
  if (url.includes("chat.deepseek.com")) return "deepseek";
  return null;
}

async function ensureTabInjected(tabId) {
  try {
    await chrome.tabs.sendMessage(tabId, { type: "PING_TAB" });
    return true;
  } catch (_) {
    try {
      await chrome.scripting.executeScript({ target: { tabId }, files: ["net_hook.js"], world: "MAIN" });
      await chrome.scripting.executeScript({ target: { tabId }, files: ["adapters.js", "content.js"] });
      await new Promise((r) => setTimeout(r, 250));
      await chrome.tabs.sendMessage(tabId, { type: "PING_TAB" });
      return true;
    } catch (_) {
      return false;
    }
  }
}

/** 在目标标签页里算账号指纹（adapters.js 挂的 WBR_ACCOUNT_FP），失败留空 → Router 走 tab 级去重。 */
async function refreshAccountFp(tabId, platform) {
  const prev = registeredTabs.get(tabId);
  if (prev && prev.account_fp) return prev.account_fp;   // 算过就缓存，账号一般不会中途换
  try {
    const [res] = await chrome.scripting.executeScript({
      target: { tabId },
      func: async (p) => {
        try {
          if (typeof window.WBR_ACCOUNT_FP !== "function") return "";
          const r = await window.WBR_ACCOUNT_FP(p, p);
          return (r && r.account_fp) || "";
        } catch (_) { return ""; }
      },
      args: [platform],
    });
    const fp = (res && res.result) || "";
    const info = registeredTabs.get(tabId);
    if (info) info.account_fp = fp;
    return fp;
  } catch (_) { return ""; }
}

async function scanOpenAiTabs() {
  await ensureConfigLoaded();
  try {
    const tabs = await chrome.tabs.query({ url: AI_URLS });
    const aliveIds = new Set();
    for (const t of tabs) {
      const platform = detectPlatform(t.url);
      if (!platform || t.id == null) continue;
      const ok = await ensureTabInjected(t.id);
      if (!ok) continue;
      aliveIds.add(t.id);
      const prev = registeredTabs.get(t.id);
      if (!prev) {
        registeredTabs.set(t.id, { platform, url: t.url, title: t.title || platform, status: "READY",
                                   windowId: t.windowId });
      } else {
        prev.platform = platform;
        prev.url = t.url;
        prev.title = t.title || platform;
        prev.windowId = t.windowId;
      }
      await refreshAccountFp(t.id, platform);
      chrome.tabs.update(t.id, { autoDiscardable: false }).catch(() => {});
    }
    for (const id of Array.from(registeredTabs.keys())) {
      if (!aliveIds.has(id)) registeredTabs.delete(id);
    }
    await syncTabsToRouter();
  } catch (_) {}
}

async function init() {
  await ensureConfigLoaded();
  extLog(`extension v${EXT_VERSION} loaded`);
  await autoBootstrapToken(false);
  await ensureOffscreen();
  chrome.runtime.sendMessage({ type: "OFFSCREEN_CONFIG", config: extConfig }).catch(() => {});
  await scanOpenAiTabs();
  chrome.alarms.create("wbr-keepalive", { periodInMinutes: 1 });
}

chrome.runtime.onInstalled.addListener(init);
chrome.runtime.onStartup.addListener(init);
chrome.alarms.onAlarm.addListener(async (a) => {
  if (a.name !== "wbr-keepalive") return;
  await ensureOffscreen().catch(() => {});
  if (!wsConnected) {
    await autoBootstrapToken(true);
    chrome.runtime.sendMessage({ type: "OFFSCREEN_CONFIG", config: extConfig }).catch(() => {});
  } else {
    await scanOpenAiTabs();
    await refreshAssignedLabel();
  }
});

chrome.tabs.onRemoved.addListener((id) => { if (registeredTabs.delete(id)) syncTabsToRouter(); });
chrome.tabs.onUpdated.addListener((id, info, tab) => {
  if (info.status === "complete" && tab?.url && detectPlatform(tab.url)) {
    scanOpenAiTabs().catch(() => {});
  }
});

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg.type === "OFFSCREEN_READY") {
    ensureConfigLoaded().then(() => autoBootstrapToken(false)).then(() => {
      chrome.runtime.sendMessage({ type: "OFFSCREEN_CONFIG", config: extConfig }).catch(() => {});
    });
    sendResponse({ ok: true });
    return true;
  }
  if (msg.type === "WS_NEED_BOOTSTRAP") {
    autoBootstrapToken(true).then(() => {
      chrome.runtime.sendMessage({ type: "OFFSCREEN_CONFIG", config: extConfig }).catch(() => {});
    });
    sendResponse({ ok: true });
    return true;
  }
  if (msg.type === "WS_STATUS") {
    wsConnected = !!msg.connected;
    if (wsConnected) { scanOpenAiTabs().catch(() => {}); refreshAssignedLabel().catch(() => {}); }
    sendResponse({ ok: true });
    return true;
  }
  if (msg.type === "TAB_HELLO" && sender.tab) {
    const prev = registeredTabs.get(sender.tab.id);
    const keepStatus = prev && (prev.status === "BUSY" || prev.status === "NEEDS_HUMAN") ? prev.status : "READY";
    registeredTabs.set(sender.tab.id, {
      platform: msg.platform, url: sender.tab.url || "", title: sender.tab.title || msg.platform, status: keepStatus
    });
    chrome.tabs.update(sender.tab.id, { autoDiscardable: false }).catch(() => {});
    ensureOffscreen().then(() => syncTabsToRouter()).catch(() => {});
    sendResponse({ ok: true });
    return true;
  }
  if (msg.type === "TAB_ACCOUNT_FP" && sender.tab) {
    const info = registeredTabs.get(sender.tab.id);
    if (info) { info.account_fp = msg.account_fp || ""; info.account_src = msg.account_src || ""; }
    syncTabsToRouter().catch(() => {});
    sendResponse({ ok: true });
    return true;
  }
  if (msg.type === "EXT_LOG") {
    extLog(msg.line || "");
    sendResponse({ ok: true });
    return true;
  }
  if (msg.type === "FETCH_IMAGE_DATA_URL" && msg.url) {
    (async () => {
      let lastErr = "", lastStatus = 0;
      for (const opts of [{ credentials: "include" }, { credentials: "omit" }]) {
        try {
          const resp = await fetch(msg.url, opts);
          lastStatus = resp.status;
          if (!resp.ok) continue;
          const ctype = resp.headers.get("content-type") || "image/png";
          const buf = await resp.arrayBuffer();
          if (!buf.byteLength || buf.byteLength > 4 * 1024 * 1024) continue;
          const bytes = new Uint8Array(buf);
          let bin = "";
          for (let i = 0; i < bytes.length; i += 8192) bin += String.fromCharCode(...bytes.subarray(i, i + 8192));
          return sendResponse({ ok: true, dataUrl: `data:${ctype.split(";")[0]};base64,${btoa(bin)}` });
        } catch (e) {
          lastErr = String(e);
        }
      }
      extLog(`img fetch failed (${lastStatus || lastErr}): ${String(msg.url).slice(0, 90)}`);
      sendResponse({ ok: false, status: lastStatus, error: lastErr });
    })();
    return true;
  }
  if (msg.type === "TAB_EVENT" && sender.tab) {
    ensureConfigLoaded().then(() => {
      const info = registeredTabs.get(sender.tab.id);
      if (info && msg.status) info.status = msg.status;
      sendWs({
        type: "worker_event",
        worker_id: `${extConfig.clientId}:${msg.platform}:${sender.tab.id}`,
        client_id: extConfig.clientId,
        browser: extConfig.browserTag,
        platform: msg.platform,
        request_id: msg.request_id || null,
        event: msg.event,
        text: msg.text || "",
        thinking: msg.thinking || "",
        html: msg.html || "",
        images: Array.isArray(msg.images) ? msg.images : [],
        blocks: Array.isArray(msg.blocks) ? msg.blocks : [],
        clean_text: msg.clean_text || "",
        detail: msg.detail || "",
        seq: msg.seq || 0,
        phase: msg.phase || "",
        partial: !!msg.partial,
        reason: msg.reason || "",
        cooldown_sec: msg.cooldown_sec || 0
      });
      if (msg.event !== "stream_update" && msg.event !== "progress") extLog(`${msg.platform}#${sender.tab.id} ${msg.event} ${msg.request_id || ""} ${msg.detail || msg.reason || ""}`);
    });
    sendResponse({ ok: true });
    return true;
  }
  if (msg.type === "WS_INCOMING") {
    const d = msg.payload || {};
    if (d.type === "focus_tab" && d.tab_id != null) {
      chrome.tabs.update(d.tab_id, { active: true }).then((t) => {
        if (t?.windowId != null) chrome.windows.update(t.windowId, { focused: true }).catch(() => {});
      }).catch(() => {});
    }
    if ((d.type === "finalize_now" || d.type === "cancel_request") && d.tab_id != null) {
      chrome.tabs.sendMessage(d.tab_id, { type: d.type === "finalize_now" ? "FINALIZE_NOW" : "CANCEL_REQUEST", request_id: d.request_id })
        .catch((e) => extLog(`${d.type} -> tab ${d.tab_id} failed: ${e?.message || e}`));
    }
    if (d.type === "dispatch_prompt" && d.tab_id != null) {
      ensureTabInjected(d.tab_id).then((ok) => {
        if (!ok) throw new Error("tab_inject_failed");
        return chrome.tabs.sendMessage(d.tab_id, { type: "RUN_PROMPT", request_id: d.request_id, prompt: d.prompt });
      }).catch((e) => {
        extLog(`dispatch to tab ${d.tab_id} failed: ${e?.message || e}`);
        sendWs({
          type: "worker_event", worker_id: d.worker_id, request_id: d.request_id,
          event: "error", detail: `tab_unreachable: ${e?.message || e}`
        });
      });
    }
    sendResponse({ ok: true });
    return true;
  }
  if (msg.type === "POPUP_GET_STATE") {
    ensureConfigLoaded().then(() => sendResponse({
      version: EXT_VERSION, config: extConfig, connected: wsConnected, logs: extLogs.slice(-60),
      tabs: Array.from(registeredTabs.entries()).map(([id, info]) => ({ id, ...info }))
    }));
    return true;
  }
  if (msg.type === "POPUP_SAVE_CONFIG") {
    ensureConfigLoaded().then(() => {
      extConfig = { ...extConfig, ...msg.config };
      return chrome.storage.local.set(extConfig);
    }).then(async () => {
      await ensureOffscreen();
      chrome.runtime.sendMessage({ type: "OFFSCREEN_CONFIG", config: extConfig }).catch(() => {});
      await syncTabsToRouter();
      sendResponse({ ok: true });
    });
    return true;
  }
});
