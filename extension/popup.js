const dot = document.getElementById("dot");
const browserTag = document.getElementById("browserTag");
const wsUrl = document.getElementById("wsUrl");
const token = document.getElementById("token");
const clientIdEl = document.getElementById("clientId");
const tabList = document.getElementById("tabList");
const msg = document.getElementById("msg");

function render(state) {
  if (!state) return;
  const verEl = document.getElementById("extVer");
  if (verEl && state.version) verEl.textContent = `v${state.version}`;
  dot.classList.toggle("on", !!state.connected);
  dot.title = state.connected ? "Connected" : "Disconnected";
  browserTag.value = state.config.browserTag || "";
  wsUrl.value = state.config.wsUrl || "ws://127.0.0.1:18865/ws";
  token.value = state.config.token || "";
  clientIdEl.textContent = state.config.clientId ? `实例 ID: ${state.config.clientId}` : "";

  const logsEl = document.getElementById("logs");
  if (logsEl) logsEl.textContent = (state.logs || []).slice().reverse().join("\n") || "（暂无）";
  if (state.tabs && state.tabs.length > 0) {
    tabList.innerHTML = state.tabs
      .map((t) => `<div class="tab-item"><span>${t.platform} (#${t.id})</span><span>${t.status}</span></div>`)
      .join("");
  } else {
    tabList.textContent = "暂无（支持 Gemini / ChatGPT / Claude / Grok / DeepSeek）";
  }
}

chrome.runtime.sendMessage({ type: "POPUP_GET_STATE" }, render);

document.getElementById("saveBtn").addEventListener("click", () => {
  chrome.runtime.sendMessage({
    type: "POPUP_SAVE_CONFIG",
    config: {
      browserTag: browserTag.value.trim() || "Browser",
      wsUrl: wsUrl.value.trim() || "ws://127.0.0.1:18865/ws",
      token: token.value.trim()
    }
  }, () => {
    msg.textContent = "已保存，正在重连 Router...";
    setTimeout(() => { chrome.runtime.sendMessage({ type: "POPUP_GET_STATE" }, render); }, 800);
  });
});
