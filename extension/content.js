// Content script（每个 AI 标签页一份）：发送 prompt、流式回传生成过程、可靠判定完成。
//
// 完成判定 = 三信号合议：网络流结束 / DOM 文本稳定 / 可见的停止按钮消失。
// 超时 = 无进展超时（任何 token、DOM 变化、网络心跳都会续命），另有 20 分钟绝对上限。
// 收尾两段式：先发纯文本 reply_done（不会因富文本快照出错而丢失），再补发 reply_rich。

(() => {
  if (window.__WBR_CONTENT_LOADED__) return;
  window.__WBR_CONTENT_LOADED__ = true;

  const host = location.hostname;
  const adapters = window.WBR_ADAPTERS || {};
  const adapter = Object.values(adapters).find((a) => a.matchHost(host));
  if (!adapter) return;

  const IDLE_TIMEOUT_MS = 150000;      // 完全无进展多久算超时
  const HARD_CAP_MS = 20 * 60 * 1000;  // 绝对上限（深度思考可能很久）
  const STREAM_INTERVAL_MS = 60;
  const DOM_STABLE_MS = 1500;

  let R = null;          // 当前请求状态
  let observer = null, tickTimer = null;

  function log(...a) {
    const line = `[${adapter.name}] ${a.map((x) => (typeof x === "string" ? x : JSON.stringify(x))).join(" ")}`;
    try { chrome.runtime.sendMessage({ type: "EXT_LOG", line }).catch(() => {}); } catch (_) {}
  }

  function notify(event, extra = {}) {
    try {
      chrome.runtime.sendMessage({
        type: "TAB_EVENT", platform: adapter.name, request_id: R ? R.id : extra.request_id, event, ...extra
      }).catch((e) => log("notify failed", event, String(e)));
    } catch (e) { log("notify threw", event, String(e)); }
  }

  function stopWatching() {
    if (observer) { try { observer.disconnect(); } catch (_) {} observer = null; }
    if (tickTimer) { clearInterval(tickTimer); tickTimer = null; }
  }

  function snapshot() {
    let dom = "", thinking = "";
    try { dom = adapter.getLastReply() || ""; } catch (e) { log("getLastReply", String(e)); }
    try { thinking = adapter.getThinking() || ""; } catch (_) {}
    return { dom, thinking };
  }

  // 新回复的正文：优先网络层（原始 markdown），其次 DOM（排除发送前就存在的旧回复）
  function currentAnswer() {
    if (!R) return "";
    if (R.netAnswer) return R.netAnswer;
    const freshDom = R.dom && (R.dom !== R.baselineReply || adapter.getReplyCount() > R.baselineCount);
    return freshDom ? R.dom : "";
  }
  function currentThinking() {
    if (!R) return "";
    if (R.netThinking) return R.netThinking;
    return R.thinkingDom && R.thinkingDom !== R.baselineThinking ? R.thinkingDom : "";
  }

  function touch() { if (R) R.lastActivity = Date.now(); }

  function emitStream(force = false) {
    if (!R) return;
    const now = Date.now();
    if (!force && now - R.lastEmit < STREAM_INTERVAL_MS) return;
    const text = currentAnswer(), thinking = currentThinking();
    if (text === R.lastEmitText && thinking === R.lastEmitThinking) return;
    R.lastEmit = now; R.lastEmitText = text; R.lastEmitThinking = thinking;
    R.seq += 1;
    notify("stream_update", { status: "BUSY", seq: R.seq, text, thinking, phase: text ? "answer" : (thinking ? "thinking" : "waiting") });
  }

  const hasCompleteEnvelope = (t) => /(?:<<<|===)HERMES_EXEC:[^\s>=]+(?:>>>|===)[\s\S]*?(?:<<<|===)END_HERMES_EXEC(?:>>>|===)/.test(String(t || ""));
  const hasRichMarkup = (t) => /```(?:html|htm|svg)\b|<Chart\b|<box\b|<antArtifact\b/i.test(String(t || ""));

  function pickFinalText(domText, netText) {
    const d = (domText || "").trim();
    const n = (netText || "").trim();
    if (!d) return n;
    if (!n) return d;
    const dEnv = hasCompleteEnvelope(d), nEnv = hasCompleteEnvelope(n);
    if (nEnv && !dEnv) return n;
    if (dEnv && !nEnv) return d;
    // 全平台统一：若网络流包含可视化代码块/协议（如 Claude visualize:show_widget、DeepSeek html/svg、ChatGPT Chart）或更完整，优先采信网络流
    if (hasRichMarkup(n) && !hasRichMarkup(d)) return n;
    if (n.length >= d.length) return n;
    return d;
  }

  async function blobToDataUrl(blob) {
    if (!blob || !blob.size || blob.size > 4 * 1024 * 1024) return "";
    return new Promise((resolve) => {
      const fr = new FileReader();
      fr.onload = () => resolve(typeof fr.result === "string" ? fr.result : "");
      fr.onerror = () => resolve("");
      fr.readAsDataURL(blob);
    });
  }

  function canvasFromLoadedImg(src) {
    try {
      const el = Array.from(document.querySelectorAll("img")).find((im) => (im.currentSrc || im.src) === src && im.complete && im.naturalWidth > 0);
      if (!el) return "";
      const c = document.createElement("canvas");
      const scale = Math.min(1, 1280 / Math.max(el.naturalWidth, el.naturalHeight));
      c.width = Math.max(1, Math.round(el.naturalWidth * scale));
      c.height = Math.max(1, Math.round(el.naturalHeight * scale));
      c.getContext("2d").drawImage(el, 0, 0, c.width, c.height);
      return c.toDataURL("image/webp", 0.9);
    } catch (_) { return ""; }
  }

  async function imageToDataUrl(src) {
    if (!src) return "";
    if (src.startsWith("data:image/")) return src.length <= 5500000 ? src : "";
    for (const opts of [{ credentials: "include" }, { credentials: "omit" }]) {
      try {
        const resp = await fetch(src, opts);
        if (resp.ok) {
          const dataUrl = await blobToDataUrl(await resp.blob());
          if (dataUrl.startsWith("data:image/")) return dataUrl;
        }
      } catch (_) {}
    }
    const fromCanvas = canvasFromLoadedImg(src);
    if (fromCanvas.startsWith("data:image/")) return fromCanvas;
    try {
      const res = await chrome.runtime.sendMessage({ type: "FETCH_IMAGE_DATA_URL", url: src });
      if (res?.ok && typeof res.dataUrl === "string" && res.dataUrl.startsWith("data:image/")) return res.dataUrl;
      log("img bg fetch fail", src.slice(0, 80), res?.error || res?.status || "unknown");
    } catch (e) {
      log("img bg fetch threw", src.slice(0, 80), String(e));
    }
    return "";
  }

  async function captureReplyMedia(reqId, baselineImgSrcs, extraBlocks) {
    const media = typeof adapter.getLastReplyMedia === "function"
      ? adapter.getLastReplyMedia()
      : { images: typeof adapter.getLastReplyImages === "function" ? adapter.getLastReplyImages() : [], blocks: [], cleanText: "" };
    let foundImgs = (media.images || []).filter((im) => !baselineImgSrcs || !baselineImgSrcs.has(im.src));
    // 全平台通用兜底：若 turn 容器失效（如 ChatGPT turn=null）或未抓到图，直接对全页大图做发前/发后差集
    if (!foundImgs.length && typeof adapter.getAllPageImages === "function") {
      const allNow = adapter.getAllPageImages();
      foundImgs = baselineImgSrcs ? allNow.filter((im) => !baselineImgSrcs.has(im.src)) : allNow.slice(-2);
    }
    const outImgs = [];
    for (const img of foundImgs.slice(0, 6)) {
      const dataUrl = await imageToDataUrl(img.src);
      if (dataUrl) {
        outImgs.push({ data_url: dataUrl, alt: img.alt || "", width: img.width || 0, height: img.height || 0 });
      } else if (/^https?:\/\//i.test(img.src)) {
        // 浏览器 CORS 拦截的外链 CDN 图交给本机 Python 后端直接下载落盘
        outImgs.push({ url: img.src, alt: img.alt || "", width: img.width || 0, height: img.height || 0 });
      }
    }
    const blocks = [...(Array.isArray(extraBlocks) ? extraBlocks : []), ...(Array.isArray(media.blocks) ? media.blocks : [])];
    const cleanText = media.cleanText || "";
    log(`media req=${reqId} imgs=${outImgs.length}/${foundImgs.length} blocks=${blocks.map((b) => b.type).join(",") || "none"} | ${media.diag || ""}`);
    if (outImgs.length || blocks.length) {
      notify("reply_media", { request_id: reqId, images: outImgs, blocks, clean_text: cleanText });
    }
  }

  function finish(reason, opts = {}) {
    if (!R) return;
    const req = R;
    stopWatching();
    // 第一段：纯文本，不做任何可能抛错的富文本处理
    let text = "";
    try {
      const s = snapshot();
      req.dom = s.dom; req.thinkingDom = s.thinking || req.thinkingDom;
      const domFresh = s.dom && (s.dom !== req.baselineReply || adapter.getReplyCount() > req.baselineCount);
      text = pickFinalText(domFresh ? s.dom : "", req.netAnswer || "");
    } catch (e) { log("finish snapshot", String(e)); text = req.netAnswer || ""; }
    R = null;
    if (!text.trim() && !opts.allowEmpty) {
      const q = safeQuota("");
      if (q.hit) { notify("quota_exhausted", { request_id: req.id, status: "COOLDOWN", detail: q.detail, cooldown_sec: q.cooldownSec }); return; }
      notify("error", { request_id: req.id, status: "READY", detail: `empty_reply (${reason})` });
      return;
    }
    notify("reply_done", { request_id: req.id, status: "READY", text: text.trim() || "(empty reply)", thinking: req.netThinking || req.thinkingDom || "",
      partial: !!opts.partial, reason });
    // 第二段：通过微任务立即执行首次富文本与媒体采集（避开 Chrome 后台标签页 60 秒 setTimeout 节流）
    Promise.resolve().then(() => {
      try {
        if (typeof adapter.getLastReplyRich === "function") {
          const rich = adapter.getLastReplyRich();
          if (rich && rich.html) notify("reply_rich", { request_id: req.id, html: rich.html });
        }
      } catch (e) { log("rich snapshot failed", String(e)); }
      captureReplyMedia(req.id, req.baselineImgSrcs, req.netBlocks).catch((e) => log("media capture failed", String(e)));
    });
    // 前台标签页再补扫一次（生图偶发晚于文字渲染）
    setTimeout(() => {
      captureReplyMedia(req.id, req.baselineImgSrcs, req.netBlocks).catch(() => {});
    }, 1800);
  }

  function safeQuota(replyText) {
    try { return adapter.detectQuota(adapter.getInput(), replyText) || { hit: false }; } catch (_) { return { hit: false }; }
  }

  function tick() {
    if (!R) return;
    const now = Date.now();
    const s = snapshot();
    if (s.dom !== R.dom) { R.dom = s.dom; R.domChangedAt = now; R.contentChangedAt = now; touch(); }
    if (s.thinking !== R.thinkingDom) { R.thinkingDom = s.thinking; R.contentChangedAt = now; touch(); }
    const gen = (() => { try { return adapter.isGenerating(); } catch (_) { return false; } })();
    if (gen) { R.sawGenerating = true; R.genSeenAt = now; }
    const answer = currentAnswer();
    if (answer || currentThinking() || gen) R.started = true;
    emitStream(false);

    const elapsed = now - R.startedAt;
    // 早期额度检测：发出去几秒仍没任何新输出且出现额度提示
    if (elapsed > 4000 && !answer && !gen && !R.netActive) {
      const q = safeQuota("");
      if (q.hit && !R.baselineQuota) {
        const id = R.id; stopWatching(); R = null;
        notify("quota_exhausted", { request_id: id, status: "COOLDOWN", detail: q.detail, cooldown_sec: q.cooldownSec });
        return;
      }
    }

    // 只看正文 DOM/网络内容变更时间，绝不混入全页 document.body 的 mutatedAt（否则 Gemini 等 SPA 会被无关变更卡死）
    const lastChange = Math.max(R.domChangedAt, R.contentChangedAt || 0);
    const settleWait = R.netDone ? DOM_STABLE_MS : (R.netSeen ? 4000 : 3500);
    const domStable = answer && now - lastChange >= DOM_STABLE_MS;
    const netWarm = R.netActive && now - R.lastNetAt < 25000;
    if (answer && !gen && !netWarm && domStable && now - lastChange >= settleWait) return finish("settled");
    // 停止按钮卡住（隐藏模板残留等）：网络已结束且 DOM 6 秒不动，也算完成
    if (answer && R.netDone && now - R.netDoneAt >= 6000 && now - R.domChangedAt >= 6000) return finish("net_done_dom_stable");
    // 网络层有正文、DOM 抓不到（选择器失效）：网络结束 4 秒后直接用网络文本
    if (R.netDone && R.netAnswer && !R.dom && now - R.netDoneAt >= 4000 && !gen) return finish("net_only");

    // 心跳：有进展就告诉 Router 我还活着（思考阶段可能没有可见文字）
    if (now - R.lastProgressSent > 5000 && now - R.lastActivity < 6000) {
      R.lastProgressSent = now;
      notify("progress", { status: "BUSY" });
    }
    // 无进展超时 / 绝对上限
    if (now - R.lastActivity > IDLE_TIMEOUT_MS || elapsed > HARD_CAP_MS) {
      if (answer) return finish(elapsed > HARD_CAP_MS ? "hard_cap" : "idle", { partial: true });
      const id = R.id, detail = `idle_timeout_${Math.round((now - R.lastActivity) / 1000)}s | started=${R.started} gen=${gen} net=${R.netSeen}`;
      stopWatching(); R = null;
      notify("timeout", { request_id: id, status: "READY", detail });
    }
  }

  function startWatching() {
    stopWatching();
    try {
      observer = new MutationObserver(() => { if (R) { R.mutatedAt = Date.now(); } });
      observer.observe(document.body, { subtree: true, childList: true, characterData: true });
    } catch (_) {}
    tickTimer = setInterval(() => { try { tick(); } catch (e) { log("tick error", String(e)); } }, 200);
  }

  async function confirmDispatch(input, id) {
    await new Promise((r) => setTimeout(r, 10000));
    if (!R || R.id !== id) return;
    const ok = R.netSeen || R.started || !window.WBR_INPUT_HAS_TEXT(input);
    if (ok) return;
    log("send not confirmed, retrying");
    try { await adapter.send(input); } catch (_) {}
    await new Promise((r) => setTimeout(r, 9000));
    if (!R || R.id !== id) return;
    if (R.netSeen || R.started || !window.WBR_INPUT_HAS_TEXT(input)) return;
    stopWatching(); R = null;
    notify("error", { request_id: id, status: "READY", detail: "send_unconfirmed_after_retry (输入框未清空或未发出请求)" });
  }

  // ---------------------------------------------------------------------------
  // 账号指纹：原始标识来自 MAIN World（net_hook.js），在这里做 SHA-256，
  // 只把 16 位匿名指纹交给 background。绝不外传明文邮箱/ID。
  // ---------------------------------------------------------------------------
  let accountRaw = "", accountFp = "";

  function sha256Hex(text) {
    try {
      return crypto.subtle.digest("SHA-256", new TextEncoder().encode(String(text)))
        .then((buf) => Array.from(new Uint8Array(buf)).map((b) => b.toString(16).padStart(2, "0")).join(""))
        .catch(() => "");
    } catch (_) { return Promise.resolve(""); }
  }

  async function onAccountIdentity(d) {
    const raw = String(d.raw || "").trim();
    if (!raw || raw === accountRaw) return;
    accountRaw = raw;
    window.__WBR_MAIN_RAW = raw;              // adapters.js 同处隔离世界，直接共享
    const hex = await sha256Hex(`${adapter.name}|${raw}`);
    if (!hex || hex.slice(0, 16) === accountFp) return;
    accountFp = hex.slice(0, 16);
    log(`account fp ${accountFp} (${d.src || "main"})`);
    try {
      chrome.runtime.sendMessage({ type: "TAB_ACCOUNT_FP", platform: adapter.name, account_fp: accountFp, account_src: d.src || "main" });
    } catch (_) {}
  }

  window.addEventListener("message", (ev) => {
    if (ev.source !== window || !ev.data || ev.data.source !== "wbr-net") return;
    const { event, status } = ev.data;
    if (event === "account_identity") { onAccountIdentity(ev.data); return; }   // 与请求状态无关
    if (event === "net_debug") { log("net:", ev.data.note || ""); return; }
    if (!R) return;
    const now = Date.now();
    if (event === "request_started" || event === "stream_active") {
      R.netSeen = true; R.netActive = true; R.lastNetAt = now; touch();
      return;
    }
    if (event === "net_text") {
      R.netSeen = true; R.netActive = true; R.lastNetAt = now; touch();
      if (typeof ev.data.answer === "string" && ev.data.answer.length >= (R.netAnswer || "").length) {
        if (ev.data.answer !== R.netAnswer) R.contentChangedAt = now;
        R.netAnswer = ev.data.answer;
      }
      if (typeof ev.data.thinking === "string" && ev.data.thinking.length >= (R.netThinking || "").length) {
        if (ev.data.thinking !== R.netThinking) R.contentChangedAt = now;
        R.netThinking = ev.data.thinking;
      }
      if (R.netAnswer || R.netThinking) R.started = true;
      emitStream(false);
      return;
    }
    if (event === "quota_429") {
      const id = R.id; stopWatching(); R = null;
      notify("quota_exhausted", { request_id: id, status: "COOLDOWN", detail: `HTTP ${status}` });
      return;
    }
    if (event === "auth_or_captcha") {
      const id = R.id; stopWatching(); R = null;
      notify("needs_human", { request_id: id, status: "NEEDS_HUMAN", detail: `HTTP ${status} / captcha` });
      return;
    }
    if (event === "stream_done") {
      const stillActive = Number(ev.data.activeCount || 0) > 0;
      if (typeof ev.data.streamText === "string" && ev.data.streamText.length >= (R.netAnswer || "").length) {
        if (ev.data.streamText !== R.netAnswer) R.contentChangedAt = now;
        R.netAnswer = ev.data.streamText;
      }
      if (typeof ev.data.thinking === "string" && ev.data.thinking.length >= (R.netThinking || "").length) {
        if (ev.data.thinking !== R.netThinking) R.contentChangedAt = now;
        R.netThinking = ev.data.thinking;
      }
      if (Array.isArray(ev.data.blocks) && ev.data.blocks.length) {
        R.netBlocks = [...(R.netBlocks || []), ...ev.data.blocks];
      }
      if (stillActive) {
        R.netActive = true; R.lastNetAt = now; touch();
      } else {
        R.netActive = false; R.netDone = true; R.netDoneAt = now; touch();
      }
      emitStream(true);
      // 后台标签页 setInterval 会被 Chrome 压到 60s 一次：网络流已真正结束且已有正文时，微任务立即收尾避免干等 60 秒
      if (!stillActive && R.netAnswer && document.visibilityState === "hidden") {
        const reqId = R.id;
        Promise.resolve().then(() => { if (R && R.id === reqId) finish("net_done_bg"); });
      }
    }
  });

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (msg.type === "PING_TAB") {
      chrome.runtime.sendMessage({ type: "TAB_HELLO", platform: adapter.name }).catch(() => {});
      sendResponse({ ok: true, platform: adapter.name, busy: !!R });
      return true;
    }
    if (msg.type === "FINALIZE_NOW") {
      if (R && (!msg.request_id || msg.request_id === R.id)) finish("router_finalize", { partial: true });
      sendResponse({ ok: true });
      return true;
    }
    if (msg.type === "CANCEL_REQUEST") {
      if (R && (!msg.request_id || msg.request_id === R.id)) { stopWatching(); R = null; }
      sendResponse({ ok: true });
      return true;
    }
    if (msg.type !== "RUN_PROMPT") return;

    const input = adapter.getInput();
    if (!input) {
      notify("error", { request_id: msg.request_id, status: "READY", detail: "input_box_not_found" });
      sendResponse({ ok: false, error: "input_box_not_found" });
      return true;
    }
    stopWatching();
    const base = snapshot();
    const now = Date.now();
    const baseImgs = typeof adapter.getAllPageImages === "function" ? adapter.getAllPageImages().map((x) => x.src) : [];
    R = {
      id: msg.request_id, startedAt: now, lastActivity: now, lastEmit: 0, lastEmitText: null, lastEmitThinking: null, seq: 0,
      baselineReply: base.dom, baselineThinking: base.thinking, baselineCount: adapter.getReplyCount(),
      baselineImgSrcs: new Set(baseImgs),
      baselineQuota: safeQuota("").hit,
      dom: base.dom, thinkingDom: base.thinking, domChangedAt: now, contentChangedAt: now, mutatedAt: now,
      netSeen: false, netActive: false, netDone: false, netDoneAt: 0, lastNetAt: 0, netAnswer: "", netThinking: "", netBlocks: [],
      started: false, sawGenerating: false, genSeenAt: 0, lastProgressSent: 0
    };
    notify("busy", { status: "BUSY" });   // = ack，Router 据此确认派单已送达

    (async () => {
      const id = R.id;
      const wrote = await window.WBR_PASTE_OR_TYPE(input, msg.prompt);
      if (!R || R.id !== id) return;
      if (!wrote) {
        R = null;
        notify("error", { request_id: id, status: "READY", detail: "input_write_failed" });
        return;
      }
      await adapter.send(input);
      if (!R || R.id !== id) return;
      R.domChangedAt = Date.now();
      startWatching();
      confirmDispatch(input, id);
    })();

    sendResponse({ ok: true });
    return true;
  });

  chrome.runtime.sendMessage({ type: "TAB_HELLO", platform: adapter.name }).catch(() => {});
})();
