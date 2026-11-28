let ws = null, reconnectTimer = null, pingTimer = null, backoffMs = 1000, failStreak = 0;
// 可靠发件队列：WS 断开期间缓存（stream_update 只保留每个请求最新一帧），重连后按序补发
const outbox = [];
const MAX_OUTBOX = 500;
function enqueue(payload) {
  if (payload && payload.type === "worker_event" && payload.event === "stream_update") {
    for (let i = outbox.length - 1; i >= 0; i--) {
      const o = outbox[i];
      if (o.type === "worker_event" && o.event === "stream_update" && o.request_id === payload.request_id) { outbox.splice(i, 1); break; }
    }
  }
  if (payload && payload.type === "register_workers") {
    for (let i = outbox.length - 1; i >= 0; i--) if (outbox[i].type === "register_workers") outbox.splice(i, 1);
  }
  outbox.push(payload);
  if (outbox.length > MAX_OUTBOX) outbox.splice(0, outbox.length - MAX_OUTBOX);
}
function flushOutbox() {
  while (outbox.length && ws?.readyState === 1) {
    const p = outbox.shift();
    try { ws.send(JSON.stringify(p)); } catch (_) { outbox.unshift(p); break; }
  }
}
let config = { wsUrl: "ws://127.0.0.1:18865/ws", token: "", browserTag: "", clientId: "" };
const sendToBg = (m) => chrome.runtime.sendMessage(m).catch(() => {});

async function fetchToken() {
  try {
    const u = new URL(config.wsUrl);
    const r = await fetch(`http://${u.host}/api/bootstrap`, { cache: "no-store" });
    if (r.ok) {
      const d = await r.json();
      if (d?.token) config.token = d.token;
    }
  } catch (_) {}
}

async function connect() {
  if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null; }
  if (!config.clientId) return;
  if (ws && (ws.readyState === 1 || ws.readyState === 0)) return;
  if (!config.token || failStreak >= 2) await fetchToken();
  const sep = config.wsUrl.includes("?") ? "&" : "?";
  const qs = `token=${encodeURIComponent(config.token)}&client_id=${encodeURIComponent(config.clientId)}&browser=${encodeURIComponent(config.browserTag || config.clientId)}`;
  try { ws = new WebSocket(`${config.wsUrl}${sep}${qs}`); }
  catch (_) { failStreak++; return scheduleReconnect(); }

  ws.onopen = () => {
    backoffMs = 1000;
    failStreak = 0;
    sendToBg({ type: "WS_STATUS", connected: true });
    setTimeout(flushOutbox, 300);
    if (pingTimer) clearInterval(pingTimer);
    pingTimer = setInterval(() => {
      if (ws?.readyState === 1) ws.send(JSON.stringify({ type: "ping", ts: Date.now() }));
    }, 20000);
  };
  ws.onmessage = (ev) => {
    try {
      const d = JSON.parse(ev.data);
      if (d.type !== "pong") sendToBg({ type: "WS_INCOMING", payload: d });
    } catch (_) {}
  };
  ws.onclose = () => {
    if (pingTimer) clearInterval(pingTimer);
    failStreak++;
    sendToBg({ type: "WS_STATUS", connected: false });
    if (failStreak >= 2) sendToBg({ type: "WS_NEED_BOOTSTRAP" });
    scheduleReconnect();
  };
  ws.onerror = () => { try { ws.close(); } catch (_) {} };
}

function scheduleReconnect() {
  if (reconnectTimer) return;
  reconnectTimer = setTimeout(() => { reconnectTimer = null; connect(); }, backoffMs);
  backoffMs = Math.min(backoffMs * 2, 10000);
}

chrome.runtime.onMessage.addListener((msg, _, sendResponse) => {
  if (msg.type === "OFFSCREEN_CONFIG") {
    config = { ...config, ...msg.config };
    if (ws) try { ws.close(); } catch (_) {}
    backoffMs = 500;
    failStreak = 0;
    connect();
    sendResponse({ ok: true });
    return true;
  }
  if (msg.type === "WS_SEND") {
    if (ws?.readyState === 1 && !outbox.length) {
      try { ws.send(JSON.stringify(msg.payload)); sendResponse({ ok: true }); }
      catch (_) { enqueue(msg.payload); sendResponse({ ok: true, queued: true }); }
    } else {
      enqueue(msg.payload);
      flushOutbox();
      sendResponse({ ok: true, queued: true });
    }
    return true;
  }
});

sendToBg({ type: "OFFSCREEN_READY" });
setTimeout(() => { if (!config.clientId) sendToBg({ type: "OFFSCREEN_READY" }); }, 1200);
