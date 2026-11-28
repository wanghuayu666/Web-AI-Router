// Runs in MAIN world to observe POST generation requests (429/403, start, active & SSE done)
// and perform native MAIN-world text insertion into rich editors (ProseMirror/Quill).

(() => {
  if (window.__WBR_NET_HOOKED__) return;
  window.__WBR_NET_HOOKED__ = true;

  const API_PATTERNS = [
    /StreamGenerate/i,                                        // Gemini Web
    /BardFrontendService/i,                                   // Gemini Web fallback
    /\/backend-api\/(f\/)?conversation(\?|$)/i,               // ChatGPT POST generation（不误捕子路径辅助请求）
    /\/api\/organizations\/.*\/completion/i,                  // Claude Web
    /\/rest\/app-chat\/conversations/i,                       // Grok Web (grok.com)
    /\/i\/api\/2\/grok\/add_response/i,                       // Grok on X
    /\/api\/v0\/chat\/completion/i                            // DeepSeek Web
  ];
  const EXCLUDE_PATTERNS = /\/(gen_title|init|textdocs|prepare)(\/|\?|$)/i;

  const isTargetUrl = (url) => !!url && typeof url === "string" && !EXCLUDE_PATTERNS.test(url) && API_PATTERNS.some((re) => re.test(url));

  // ---------------------------------------------------------------------------
  // 账号标识采集（这里是 MAIN World）
  //
  // 隔离世界（content.js / adapters.js）读不到页面自己的 window.WIZ_global_data /
  // __NEXT_DATA__ —— 这就是之前 account_fp 一直是空、同账号多标签去重不生效的根因。
  // 隐私红线：只读页面**已经拿到**的身份信息，绝不额外发请求、绝不碰 cookie 里的 token。
  // ---------------------------------------------------------------------------
  const ACCOUNT_GLOBALS = {
    gemini: ["WIZ_global_data.oPEP7c"],                                    // 稳定邮箱（SNlM0e 会随会话变，不用）
    chatgpt: ["__NEXT_DATA__.props.pageProps.user.email", "__NEXT_DATA__.props.pageProps.user.id"],
    claude: ["__NEXT_DATA__.props.pageProps.account.email_address", "__NEXT_DATA__.props.pageProps.account.uuid"],
    grok: ["__NEXT_DATA__.props.pageProps.user.screen_name", "__NEXT_DATA__.props.pageProps.user.user_id"],
    deepseek: ["__NEXT_DATA__.props.pageProps.user.id", "__NEXT_DATA__.props.pageProps.user.email"]
  };
  // 页面自己会拉的身份接口：拷一份响应解析出 id/email，绝不主动调用
  const ACCOUNT_APIS = [
    { re: /\/api\/auth\/session(\?|$)/i, pick: (j) => j?.user?.email || j?.user?.id },
    { re: /\/backend-api\/me(\?|$)/i, pick: (j) => j?.email || j?.id },
    { re: /\/api\/auth\/current_account/i, pick: (j) => j?.email_address || j?.uuid },
    { re: /\/api\/v0\/users\/current/i, pick: (j) => j?.data?.biz_data?.user?.id || j?.data?.user?.id || j?.id },
    { re: /\/i\/api\/1\.1\/account\/settings/i, pick: (j) => j?.screen_name || j?.user_id_str }
  ];
  let lastAccountRaw = "";

  function platformKey() {
    const h = location.hostname;
    if (h.includes("gemini.google.com")) return "gemini";
    if (h.includes("chatgpt.com") || h.includes("chat.openai.com")) return "chatgpt";
    if (h.includes("claude.ai")) return "claude";
    if (h.includes("grok.com") || h.includes("x.com")) return "grok";
    if (h.includes("deepseek.com")) return "deepseek";
    return "";
  }

  function publishAccount(raw, src) {
    const v = String(raw || "").trim().slice(0, 300);
    if (!v || v === lastAccountRaw) return;    // 去重：同一标识只发一次
    lastAccountRaw = v;
    post("account_identity", { platform: platformKey(), raw: v, src: src || "main" });
  }

  function readAccountFromGlobals() {
    for (const p of ACCOUNT_GLOBALS[platformKey()] || []) {
      try {
        const v = p.split(".").reduce((o, k) => (o == null ? o : o[k]), window);
        if (typeof v === "string" && v.trim()) return v.trim();
      } catch (_) {}
    }
    return "";
  }

  const accountApiFor = (url) => (url && ACCOUNT_APIS.find((a) => a.re.test(url))) || null;
  const kickAccount = () => { const v = readAccountFromGlobals(); if (v) publishAccount(v, "global"); };
  kickAccount();                               // 首屏（页面已注入过的全局）
  setTimeout(kickAccount, 1500);               // SPA 路由/水合后再补
  setTimeout(kickAccount, 5000);
  window.addEventListener("popstate", kickAccount);

  // ---------------------------------------------------------------------------
  // 平台流解析器：把各家私有流协议还原成累计的 { answer, thinking }
  // 解析失败不影响页面（全部 try/catch），content.js 会自动退回 DOM 抓取
  // ---------------------------------------------------------------------------
  function makeParser(url) {
    const st = { answer: "", thinking: "", lastPath: "", lastKind: "answer", ctype: "text", role: "", recipient: "all", blocks: {}, tools: {}, netBlocks: [], fragKind: "answer" };
    const host = location.hostname;

    function pushKind(kind, txt) {
      if (typeof txt !== "string" || !txt) return;
      if (kind === "thinking") st.thinking += txt; else st.answer += txt;
    }

    function tryParseClaudeWeather(obj) {
      try {
        const raw = typeof obj === "string" ? JSON.parse(obj) : obj;
        if (!raw || typeof raw !== "object") return null;
        const d = raw.data || raw.weather || raw.current || raw;
        const loc = d.location?.name || d.location || raw.location?.name || raw.location || d.city || "";
        const cur = d.current || d;
        const temp = cur.temperature ?? cur.temp ?? cur.temp_c ?? cur.temperature_c;
        if (temp == null && !loc) return null;
        const cond = cur.condition?.text || cur.condition || cur.weather || cur.summary || "";
        const daily = Array.isArray(d.daily) ? d.daily[0] : (Array.isArray(d.forecast) ? d.forecast[0] : {});
        const high = daily?.high ?? daily?.max_temp ?? daily?.temp_max ?? d.high ?? null;
        const low = daily?.low ?? daily?.min_temp ?? daily?.temp_min ?? d.low ?? null;
        const rainProb = daily?.precip_prob ?? daily?.rain_prob ?? cur.precip_prob ?? null;
        const rawHourly = Array.isArray(d.hourly) ? d.hourly : [];
        const hourly = rawHourly.slice(0, 10).map((h) => ({
          time: String(h.time || h.hour || "").slice(-5),
          rain: h.precip_prob != null ? `${h.precip_prob}%` : "",
          temp: Number(h.temperature ?? h.temp ?? h.temp_c)
        })).filter((h) => !Number.isNaN(h.temp));
        return { type: "weather", location: String(loc || "实时天气"), temp: temp != null ? Number(temp) : null, unit: "°C", condition: String(cond), high: high != null ? Number(high) : null, low: low != null ? Number(low) : null, rainProb: rainProb != null ? Number(rainProb) : null, hourly, source: "Claude Weather" };
      } catch (_) { return null; }
    }

    function flushClaudeTool(idx) {
      const t = st.tools[idx];
      if (!t || t.emitted) return;
      let parsed = t.inputObj || null;
      if (!parsed && t.jsonBuf.trim()) {
        try { parsed = JSON.parse(t.jsonBuf); } catch (_) { return; }
      }
      if (!parsed || typeof parsed !== "object") return;
      t.emitted = true;
      if (/weather/i.test(t.name || "")) {
        const wb = tryParseClaudeWeather(parsed);
        if (wb) { st.netBlocks.push(wb); return; }
      }
      const raw = parsed.widget_code || parsed.svg || parsed.html || parsed.content || parsed.file_text || parsed.code || parsed.text || "";
      if (typeof raw !== "string" || raw.trim().length < 20) return;
      const typ = String(parsed.type || parsed.language || parsed.format || "").toLowerCase();
      const trimmed = raw.trim();
      if (typ.includes("svg") || /^<svg[\s>]/i.test(trimmed)) {
        pushKind("answer", `\n\n\`\`\`svg\n${trimmed}\n\`\`\`\n\n`);
      } else if (typ.includes("html") || /<(!doctype|html|canvas|svg|style|script|div)\b/i.test(trimmed)) {
        pushKind("answer", `\n\n\`\`\`html\n${trimmed}\n\`\`\`\n\n`);
      }
    }

    // Claude: event: content_block_start / content_block_delta / content_block_stop（支持 tool_use / server_tool_use / tool_result）
    function claude(obj) {
      if (obj.type === "content_block_start" && obj.content_block) {
        const bt = obj.content_block.type;
        const isTool = bt === "tool_use" || bt === "server_tool_use" || bt === "tool_result";
        st.blocks[obj.index] = bt === "thinking" ? "thinking" : (bt === "text" ? "answer" : (isTool ? "tool_use" : "other"));
        if (bt === "text" && obj.content_block.text) pushKind("answer", obj.content_block.text);
        if (bt !== "text" && bt !== "thinking") {
          post("net_debug", { note: `claude block#${obj.index} type=${bt} name=${obj.content_block.name || ""}` });
        }
        if (isTool) {
          let initInput = null;
          if (obj.content_block.input && typeof obj.content_block.input === "object" && Object.keys(obj.content_block.input).length) initInput = obj.content_block.input;
          else if (bt === "tool_result" && obj.content_block.content) {
            const c = obj.content_block.content;
            const txt = Array.isArray(c) ? c.map((x) => (typeof x === "string" ? x : (x?.text || JSON.stringify(x)))).join("\n") : (typeof c === "string" ? c : JSON.stringify(c));
            const wb = /weather/i.test(obj.content_block.name || "") ? tryParseClaudeWeather(txt) : null;
            if (wb) st.netBlocks.push(wb);
          }
          st.tools[obj.index] = { name: obj.content_block.name || "", jsonBuf: "", inputObj: initInput, emitted: false };
        }
        return;
      }
      if (obj.type === "content_block_delta" && obj.delta) {
        const kind = st.blocks[obj.index] || (obj.delta.type === "thinking_delta" ? "thinking" : "answer");
        if (obj.delta.type === "text_delta") {
          if (kind === "tool_use" && st.tools[obj.index]) st.tools[obj.index].jsonBuf += obj.delta.text || "";
          else pushKind(kind === "thinking" ? "thinking" : "answer", obj.delta.text);
        } else if (obj.delta.type === "thinking_delta") pushKind("thinking", obj.delta.thinking);
        else if (obj.delta.type === "input_json_delta" && st.tools[obj.index]) {
          st.tools[obj.index].jsonBuf += obj.delta.partial_json || "";
        }
        return;
      }
      if (obj.type === "content_block_stop" && st.tools[obj.index]) {
        flushClaudeTool(obj.index);
        return;
      }
      if (typeof obj.completion === "string") pushKind("answer", obj.completion);
    }

    // ChatGPT: delta 编码 v1（add / append / patch / 省略 p 的续写）以及旧版整段 message
    function chatgptApply(op) {
      if (!op || typeof op !== "object") return;
      if (Array.isArray(op.v) && (op.o === "patch" || (!op.o && !op.p && op.v.some((x) => x && typeof x === "object" && ("v" in x || "p" in x || "o" in x))))) {
        op.v.forEach(chatgptApply);
        return;
      }
      const hasP = typeof op.p === "string";
      const rawPath = hasP ? op.p : st.lastPath;
      const isContentPath = (p) => /\/message\/content\/parts\/0|\/thoughts\/|\/summary|reasoning/.test(p);
      if (hasP && (isContentPath(op.p) || op.p === "")) st.lastPath = op.p;
      const v = op.v;
      if ((op.o === "add" || (!op.o && !hasP)) && v && typeof v === "object" && v.message) {
        const msg = v.message;
        st.role = msg.author?.role || st.role;
        st.ctype = msg.content?.content_type || st.ctype;
        st.recipient = msg.recipient || "all";
        if (st.role === "assistant" && st.ctype === "text" && st.recipient === "all") {
          st.lastPath = "/message/content/parts/0";
          if (Array.isArray(msg.content?.parts) && typeof msg.content.parts[0] === "string") {
            const part0 = msg.content.parts[0];
            if (part0 || !st.answer) st.answer = part0;
          }
        } else if (st.ctype === "thoughts" || st.ctype === "reasoning_recap") {
          st.lastPath = "/message/content/thoughts/0/content";
        }
        return;
      }
      if (typeof v === "string") {
        if (st.role && st.role !== "assistant") return;
        // 过滤发给内部工具（dalle.text2im / image_gen / python / web 等）的调用参数，防止 JSON 碎片污染正文
        if (st.recipient && st.recipient !== "all") return;
        if (st.ctype === "code" || st.ctype === "execution_output") return;
        if (hasP && op.p && !isContentPath(op.p)) return;
        const path = rawPath;
        if (/\/thoughts\/|\/summary|reasoning/.test(path) || st.ctype === "thoughts" || st.ctype === "reasoning_recap") {
          if (op.o === "replace") st.thinking = v; else pushKind("thinking", v);
        } else if (/\/message\/content\/parts\/0/.test(path) || !path) {
          if (op.o === "replace") st.answer = v; else pushKind("answer", v);
        }
        return;
      }
      if (Array.isArray(v) && /\/thoughts/.test(rawPath)) {
        v.forEach((t) => { if (t && typeof t === "object") pushKind("thinking", (t.summary ? `**${t.summary}**\n` : "") + (t.content || "") + "\n"); });
      }
    }
    function chatgpt(obj) {
      if (obj.message && obj.message.author && obj.message.content) {   // 旧版：每帧整段
        st.role = obj.message.author.role;
        st.ctype = obj.message.content.content_type;
        st.recipient = obj.message.recipient || "all";
        if (st.role === "assistant" && st.ctype === "text" && st.recipient === "all" && Array.isArray(obj.message.content.parts)) {
          st.answer = String(obj.message.content.parts[0] || "");
        }
        return;
      }
      chatgptApply(obj);
    }

    // DeepSeek: {"p":"response/content","o":"APPEND","v":".."} / {"v":".."} / fragments(THINK/RESPONSE)
    function deepseek(obj) {
      const path = typeof obj.p === "string" ? obj.p : st.lastPath;
      if (typeof obj.p === "string") st.lastPath = obj.p;
      const v = obj.v;
      if (v && typeof v === "object" && !Array.isArray(v) && v.response) {
        const r = v.response;
        if (Array.isArray(r.fragments)) r.fragments.forEach((f) => { st.fragKind = f.type === "THINK" ? "thinking" : "answer"; pushKind(st.fragKind, f.content || ""); });
        if (typeof r.thinking_content === "string") st.thinking = r.thinking_content;
        if (typeof r.content === "string") st.answer = r.content;
        return;
      }
      if (Array.isArray(v) && /fragments/.test(path)) {
        v.forEach((f) => { if (f && typeof f === "object") { st.fragKind = f.type === "THINK" ? "thinking" : "answer"; pushKind(st.fragKind, f.content || ""); } });
        return;
      }
      if (typeof v !== "string") return;
      if (/thinking/.test(path)) pushKind("thinking", v);
      else if (/fragments/.test(path)) pushKind(st.fragKind, v);
      else if (/response\/content|^$/.test(path) || !path) pushKind("answer", v);
    }

    // Grok: 换行分隔 JSON {"result":{"response":{"token":"..","isThinking":false}}}
    function grok(obj) {
      const r = obj.result?.response || obj.result || {};
      if (typeof r.token === "string") pushKind(r.isThinking ? "thinking" : "answer", r.token);
      if (r.modelResponse && typeof r.modelResponse.message === "string") st.answer = r.modelResponse.message;
    }

    // Gemini: )]}' + 长度前缀分块 [["wrb.fr",null,"<json>"]]，内层 [4][0][1][0] 为累计正文
    function geminiChunk(text) {
      const lines = text.split("\n");
      for (const ln of lines) {
        const t = ln.trim();
        if (!t.startsWith("[")) continue;
        let arr;
        try { arr = JSON.parse(t); } catch (_) { continue; }
        if (!Array.isArray(arr)) continue;
        for (const item of arr) {
          if (!Array.isArray(item) || item[0] !== "wrb.fr" || typeof item[2] !== "string") continue;
          let inner;
          try { inner = JSON.parse(item[2]); } catch (_) { continue; }
          const cand = inner?.[4]?.[0];
          const ans = cand?.[1]?.[0];
          if (typeof ans === "string" && ans.length >= st.answer.length) st.answer = ans;
          const th = cand?.[37]?.[0]?.[0];
          if (typeof th === "string" && th.length >= st.thinking.length) st.thinking = th;
        }
      }
    }

    function onJson(obj) {
      if (!obj || typeof obj !== "object") return;
      if (host.includes("claude.ai")) return claude(obj);
      if (host.includes("chatgpt.com") || host.includes("openai.com")) return chatgpt(obj);
      if (host.includes("deepseek.com")) return deepseek(obj);
      if (host.includes("grok.com") || host.includes("x.com")) return grok(obj);
      // 通用 OpenAI 兼容
      if (Array.isArray(obj.choices)) {
        const d = obj.choices[0]?.delta || {};
        pushKind("thinking", d.reasoning_content || "");
        pushKind("answer", d.content || "");
      }
    }

    let buf = "", geminiBuf = "";
    return {
      state: st,
      feed(text) {
        if (host.includes("gemini.google.com")) { geminiBuf += text; geminiChunk(geminiBuf); return; }
        buf += text;
        const lines = buf.split("\n");
        buf = lines.pop() || "";
        for (const raw of lines) {
          const line = raw.trim();
          if (!line || line.startsWith("event:") || line.startsWith(":") || line.startsWith("id:")) continue;
          let payload = line.startsWith("data:") ? line.slice(5).trim() : line;
          if (!payload || payload === "[DONE]") continue;
          if (payload[0] !== "{" && payload[0] !== "[") continue;
          try { onJson(JSON.parse(payload)); } catch (_) {}
        }
      },
      flush() {
        if (buf.trim()) { const b = buf; buf = ""; this.feed(b + "\n"); }
        Object.keys(st.tools).forEach((k) => flushClaudeTool(k));
      }
    };
  }

  function post(event, extra) {
    try { window.postMessage({ source: "wbr-net", event, ...extra }, "*"); } catch (_) {}
  }

  let activeStreams = 0;

  function trackStream(reqUrl, status, onChunkSource) {
    activeStreams += 1;
    const parser = makeParser(reqUrl);
    let bytes = 0, lastBeat = 0, lastEmit = 0, lastAns = -1, lastThk = -1, closed = false;
    const emit = (force) => {
      const now = Date.now();
      if (now - lastBeat >= 450) { lastBeat = now; post("stream_active", { url: reqUrl, bytes, activeCount: activeStreams }); }
      if (!force && lastEmit > 0 && now - lastEmit < 50) return;
      const s = parser.state;
      if (s.answer.length === lastAns && s.thinking.length === lastThk) return;
      lastEmit = now; lastAns = s.answer.length; lastThk = s.thinking.length;
      post("net_text", { url: reqUrl, answer: s.answer, thinking: s.thinking, activeCount: activeStreams });
    };
    return {
      chunk(text, n) { bytes += n || text.length; try { parser.feed(text); } catch (_) {} emit(false); },
      done() {
        if (closed) return;
        closed = true;
        activeStreams = Math.max(0, activeStreams - 1);
        try { parser.flush(); } catch (_) {}
        emit(true);
        post("stream_done", { url: reqUrl, status, bytes, streamText: parser.state.answer, thinking: parser.state.thinking, blocks: parser.state.netBlocks || [], activeCount: activeStreams });
      }
    };
  }

  // ---------------- fetch ----------------
  const origFetch = window.fetch;
  window.fetch = async function (...args) {
    const req = args[0], init = args[1];
    const reqUrl = typeof req === "string" ? req : (req && req.url) || String(req || "");
    const reqMethod = String((init && init.method) || (req && req.method) || "GET").toUpperCase();
    const matched = reqMethod === "POST" && isTargetUrl(reqUrl);

    if (matched) post("request_started", { url: reqUrl });
    const resp = await origFetch.apply(this, args);
    const accApi = accountApiFor(reqUrl);
    if (accApi) {
      try {
        const v = accApi.pick(await resp.clone().json());
        if (v) publishAccount(v, "api");
      } catch (_) {}
    }
    if (!matched) return resp;

    const status = resp.status;
    if (status === 429) { post("quota_429", { url: reqUrl, status }); return resp; }
    if (status === 403 || resp.headers.get("cf-mitigated")) { post("auth_or_captcha", { url: reqUrl, status }); return resp; }

    try {
      const clone = resp.clone();
      if (clone.body && clone.body.getReader) {
        const reader = clone.body.getReader();
        const decoder = new TextDecoder("utf-8");
        const tr = trackStream(reqUrl, status);
        (async () => {
          try {
            while (true) {
              const { done, value } = await reader.read();
              if (done) break;
              if (value) tr.chunk(decoder.decode(value, { stream: true }), value.byteLength);
            }
          } catch (_) {}
          tr.done();
        })();
      } else {
        post("stream_done", { url: reqUrl, status, bytes: 0, streamText: "" });
      }
    } catch (_) {
      post("stream_done", { url: reqUrl, status, bytes: 0, streamText: "" });
    }
    return resp;
  };

  // ---------------- XMLHttpRequest（Gemini 走 XHR 流式） ----------------
  const XO = XMLHttpRequest.prototype.open, XS = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (method, url, ...rest) {
    this.__wbr = { method: String(method || "GET").toUpperCase(), url: String(url || "") };
    const accApi = accountApiFor(this.__wbr.url);
    if (accApi) {
      this.addEventListener("loadend", () => {
        try {
          const v = accApi.pick(JSON.parse(this.responseText));
          if (v) publishAccount(v, "api");
        } catch (_) {}
      });
    }
    return XO.call(this, method, url, ...rest);
  };
  XMLHttpRequest.prototype.send = function (...args) {
    const meta = this.__wbr;
    if (meta && meta.method === "POST" && isTargetUrl(meta.url)) {
      post("request_started", { url: meta.url });
      let seen = 0, tr = null;
      const pump = () => {
        try {
          if (!tr) tr = trackStream(meta.url, this.status);
          const txt = this.responseText || "";
          if (txt.length > seen) { tr.chunk(txt.slice(seen), txt.length - seen); seen = txt.length; }
        } catch (_) {}
      };
      this.addEventListener("progress", pump);
      this.addEventListener("loadend", () => {
        if (this.status === 429) post("quota_429", { url: meta.url, status: 429 });
        else if (this.status === 403) post("auth_or_captcha", { url: meta.url, status: 403 });
        pump();
        if (tr) tr.done(); else post("stream_done", { url: meta.url, status: this.status, bytes: 0, streamText: "" });
      });
    }
    return XS.apply(this, args);
  };

  window.addEventListener("message", (ev) => {
    if (ev.source !== window || !ev.data || ev.data.source !== "wbr-content" || ev.data.action !== "write_input") return;
    const { reqId, text } = ev.data;
    const el = document.querySelector("[data-wbr-target='1']");
    if (!el) {
      window.postMessage({ source: "wbr-main", event: "write_done", reqId, ok: false }, "*");
      return;
    }
    let ok = false;
    try {
      el.focus();
      if (el.tagName === "TEXTAREA" || el.tagName === "INPUT") {
        const proto = el.tagName === "TEXTAREA" ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
        const setter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
        if (setter) setter.call(el, text);
        else el.value = text;
        el.dispatchEvent(new Event("input", { bubbles: true }));
        el.dispatchEvent(new Event("change", { bubbles: true }));
        ok = (el.value || "").trim().length > 0;
      } else {
        const sel = window.getSelection();
        const range = document.createRange();
        range.selectNodeContents(el);
        sel.removeAllRanges();
        sel.addRange(range);
        document.execCommand("delete", false, null);

        const dt = new DataTransfer();
        dt.setData("text/plain", text);
        el.dispatchEvent(new ClipboardEvent("paste", { bubbles: true, cancelable: true, clipboardData: dt }));

        const minExpect = Math.max(1, Math.floor(text.trim().length * 0.5));
        if ((el.innerText || "").trim().length < minExpect) document.execCommand("insertText", false, text);
        if ((el.innerText || "").trim().length < minExpect) {
          el.replaceChildren(...text.split("\n").map((ln) => {
            const p = document.createElement("p");
            p.textContent = ln || "\u200B";
            return p;
          }));
          el.dispatchEvent(new InputEvent("input", { bubbles: true, inputType: "insertFromPaste", data: text }));
        }
        ok = (el.innerText || "").trim().length >= minExpect;
      }
    } catch (_) { ok = false; }
    el.removeAttribute("data-wbr-target");
    window.postMessage({ source: "wbr-main", event: "write_done", reqId, ok }, "*");
  });
})();
