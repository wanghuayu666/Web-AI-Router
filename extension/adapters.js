// Site adapters, DOM->Markdown serializer, and high-fidelity dark-mode HTML snapshotter.
(() => {
  function pasteOrTypeViaMain(el, text) {
    return new Promise((resolve) => {
      const reqId = `wr-${Date.now()}-${Math.random().toString(16).slice(2, 6)}`;
      el.setAttribute("data-wbr-target", "1");
      const timer = setTimeout(() => {
        window.removeEventListener("message", onMsg);
        el.removeAttribute("data-wbr-target");
        resolve(fallbackWrite(el, text));
      }, 900);
      function onMsg(ev) {
        if (ev.source !== window || !ev.data || ev.data.source !== "wbr-main" || ev.data.reqId !== reqId) return;
        clearTimeout(timer);
        window.removeEventListener("message", onMsg);
        resolve(ev.data.ok ? true : fallbackWrite(el, text));
      }
      window.addEventListener("message", onMsg);
      window.postMessage({ source: "wbr-content", action: "write_input", reqId, text }, "*");
    });
  }

  function fallbackWrite(el, text) {
    try {
      el.focus();
      if (el.tagName === "TEXTAREA" || el.tagName === "INPUT") {
        const proto = el.tagName === "TEXTAREA" ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
        const setter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
        if (setter) setter.call(el, text); else el.value = text;
        el.dispatchEvent(new Event("input", { bubbles: true }));
        el.dispatchEvent(new Event("change", { bubbles: true }));
        return (el.value || "").trim().length > 0;
      }
      el.innerText = text;
      el.dispatchEvent(new InputEvent("input", { bubbles: true, inputType: "insertText", data: text }));
      return (el.innerText || "").trim().length > 0;
    } catch (_) { return false; }
  }

  function clickFirst(selectors) {
    for (const sel of selectors) {
      const btn = document.querySelector(sel);
      if (btn && !btn.disabled && btn.getAttribute("aria-disabled") !== "true") { btn.click(); return true; }
    }
    return false;
  }

  function clickWhenReady(selectors, input, timeoutMs = 2400) {
    return new Promise((resolve) => {
      const start = Date.now();
      const attempt = () => {
        if (clickFirst(selectors)) return resolve(true);
        if (Date.now() - start >= timeoutMs) {
          input?.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, cancelable: true }));
          return resolve(false);
        }
        setTimeout(attempt, 150);
      };
      attempt();
    });
  }

  function findFirst(selectors) {
    let fallback = null;
    for (const sel of selectors) {
      for (const el of document.querySelectorAll(sel)) {
        const r = el.getBoundingClientRect();
        if (r.width > 0 && r.height > 0) return el;
        if (!fallback) fallback = el;
      }
    }
    return fallback;
  }

  function findLastNode(selectors) {
    for (const sel of selectors) {
      const nodes = document.querySelectorAll(sel);
      if (nodes && nodes.length > 0) {
        const last = nodes[nodes.length - 1];
        if ((last.innerText || last.textContent || "").trim() || last.querySelector("img, svg, canvas, table")) return last;
      }
    }
    return null;
  }

  function stripUiChrome(clone) {
    clone.querySelectorAll("script, style, iframe, object, embed, foreignObject, noscript, textarea, input").forEach((n) => n.remove());
    clone.querySelectorAll("button, [role='button'], .code-block-decoration, .copy-code-button").forEach((b) => {
      const txt = (b.innerText || b.textContent || "").trim();
      if (b.closest("pre") || /^(copy|复制|retry|重试|edit|编辑|share|分享)$/i.test(txt) || /copy|复制|thumb|赞|踩/i.test(txt)) b.remove();
    });
  }

  function tableToMarkdown(tbl) {
    const trs = Array.from(tbl.querySelectorAll("tr"));
    if (!trs.length) return "";
    const rows = trs.map((tr) => Array.from(tr.children).map((c) => domToMdNode(c).replace(/\s*\n+\s*/g, " ").replace(/\|/g, "\\|").trim()));
    const cols = Math.max(...rows.map((r) => r.length), 1);
    const pad = (r) => Array.from({ length: cols }, (_, i) => r[i] || "");
    const hdr = pad(rows[0]);
    const sep = Array.from({ length: cols }, () => "---");
    const body = rows.slice(1).map((r) => `| ${pad(r).join(" | ")} |`).join("\n");
    return `\n\n| ${hdr.join(" | ")} |\n| ${sep.join(" | ")} |${body ? "\n" + body : ""}\n\n`;
  }

  function domToMdNode(node, listDepth = 0) {
    if (!node) return "";
    if (node.nodeType === 3) return node.nodeValue || "";
    if (node.nodeType !== 1) return "";
    const tag = node.tagName;
    if (["BUTTON", "SCRIPT", "STYLE", "NOSCRIPT", "SVG"].includes(tag)) return "";
    if (tag === "BR") return "\n";
    if (tag === "HR") return "\n\n---\n\n";
    if (tag === "PRE") {
      const code = node.querySelector("code");
      const lang = (code?.className || "").match(/language-([a-zA-Z0-9_-]+)/)?.[1] || "";
      const raw = (code ? code.textContent : node.textContent) || "";
      return `\n\n\`\`\`${lang}\n${raw.replace(/^\n+|\n+$/g, "")}\n\`\`\`\n\n`;
    }
    if (tag === "CODE") return `\`${(node.textContent || "").replace(/`/g, "\\`")}\``;
    if (tag === "TABLE") return tableToMarkdown(node);
    if (tag === "UL" || tag === "OL") {
      const items = Array.from(node.children).filter((c) => c.tagName === "LI").map((li, i) => {
        const prefix = tag === "OL" ? `${i + 1}. ` : "- ";
        const txt = Array.from(li.childNodes).map((c) => domToMdNode(c, listDepth + 1)).join("").trim().replace(/\n{2,}/g, "\n  ");
        return `${"  ".repeat(listDepth)}${prefix}${txt}`;
      });
      return `\n${items.join("\n")}\n`;
    }
    const inner = Array.from(node.childNodes).map((c) => domToMdNode(c, listDepth)).join("");
    if (/^H[1-6]$/.test(tag)) return `\n\n${"#".repeat(Number(tag[1]))} ${inner.trim()}\n\n`;
    if (tag === "STRONG" || tag === "B") return inner.trim() ? `**${inner.trim()}**` : "";
    if (tag === "EM" || tag === "I") return inner.trim() ? `*${inner.trim()}*` : "";
    if (tag === "BLOCKQUOTE") return `\n\n${inner.trim().split("\n").map((l) => `> ${l}`).join("\n")}\n\n`;
    if (tag === "A") {
      const href = node.getAttribute("href") || "";
      return /^https?:\/\//i.test(href) && inner.trim() ? `[${inner.trim()}](${href})` : inner;
    }
    if (["P", "DIV", "SECTION", "ARTICLE", "HEADER", "FOOTER"].includes(tag)) {
      return inner.trim() ? `\n\n${inner.trim()}\n\n` : "";
    }
    return inner;
  }

  function extractStructuredText(root) {
    if (!root) return "";
    const clone = root.cloneNode(true);
    stripUiChrome(clone);
    const md = domToMdNode(clone).replace(/\n{3,}/g, "\n\n").trim();
    return md || (clone.innerText || clone.textContent || "").trim();
  }

  function parseLuminance(rgbStr) {
    const m = String(rgbStr || "").match(/rgba?\((\d+),\s*(\d+),\s*(\d+)(?:,\s*([0-9.]+))?\)/);
    if (!m) return null;
    const a = m[4] !== undefined ? Number(m[4]) : 1;
    if (a < 0.05) return null;
    return (0.2126 * Number(m[1]) + 0.7152 * Number(m[2]) + 0.0722 * Number(m[3])) / 255;
  }

  function isPureWhiteColor(c) {
    const s = String(c || "").trim().toLowerCase();
    if (s === "#fff" || s === "#ffffff" || s === "white") return true;
    const m = s.match(/rgba?\((\d+),\s*(\d+),\s*(\d+)(?:,\s*([0-9.]+))?\)/);
    if (!m) return false;
    const a = m[4] !== undefined ? Number(m[4]) : 1;
    return a > 0.8 && Number(m[1]) >= 248 && Number(m[2]) >= 248 && Number(m[3]) >= 248;
  }

  function inlineSvgUses(liveSvg, cloneSvg) {
    cloneSvg.querySelectorAll("use").forEach((u) => {
      const href = u.getAttribute("href") || u.getAttribute("xlink:href") || "";
      if (!href.startsWith("#")) return;
      const sym = document.getElementById(href.slice(1));
      if (!sym) return;
      if (!cloneSvg.getAttribute("viewBox") && sym.getAttribute("viewBox")) cloneSvg.setAttribute("viewBox", sym.getAttribute("viewBox"));
      const g = document.createElementNS("http://www.w3.org/2000/svg", "g");
      Array.from(sym.childNodes).forEach((ch) => g.appendChild(ch.cloneNode(true)));
      u.replaceWith(g);
    });
    const rect = liveSvg.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0) {
      cloneSvg.setAttribute("width", String(Math.min(Math.round(rect.width), 720)));
      cloneSvg.setAttribute("height", String(Math.min(Math.round(rect.height), 480)));
    }
    const svgTags = new Set(["PATH", "CIRCLE", "RECT", "ELLIPSE", "LINE", "POLYLINE", "POLYGON", "TEXT", "TSPAN"]);
    const liveNodes = liveSvg.querySelectorAll("*");
    const cloneNodes = cloneSvg.querySelectorAll("*");
    const n = Math.min(liveNodes.length, cloneNodes.length);
    for (let i = 0; i < n; i++) {
      const ln = liveNodes[i], cn = cloneNodes[i];
      if (!svgTags.has((ln.tagName || "").toUpperCase())) continue;
      try {
        const cs = window.getComputedStyle(ln);
        const tag = ln.tagName.toUpperCase();
        if (tag === "RECT" && isPureWhiteColor(cs.fill)) {
          const r = ln.getBoundingClientRect();
          if (rect.width > 0 && r.width >= rect.width * 0.85 && r.height >= rect.height * 0.85) {
            cn.setAttribute("fill", "transparent");
            continue;
          }
        }
        if (cs.fill && cs.fill !== "none") cn.setAttribute("fill", cs.fill);
        if (cs.stroke && cs.stroke !== "none") cn.setAttribute("stroke", cs.stroke);
        if (cs.strokeWidth && cs.strokeWidth !== "0px") cn.setAttribute("stroke-width", cs.strokeWidth);
        if (cs.opacity && cs.opacity !== "1") cn.setAttribute("opacity", cs.opacity);
        if ((tag === "TEXT" || tag === "TSPAN") && cs.fontSize) {
          cn.setAttribute("font-size", cs.fontSize);
          const lum = parseLuminance(cs.fill);
          if (lum !== null && lum < 0.25) cn.setAttribute("fill", "#e4e4e7");
        }
      } catch (_) {}
    }
  }

  function isBlankCanvas(canvas) {
    try {
      const w = canvas.width, h = canvas.height;
      if (!w || !h) return true;
      const ctx = canvas.getContext("2d", { willReadFrequently: true });
      if (!ctx) return false;
      const stepX = Math.max(1, Math.floor(w / 12)), stepY = Math.max(1, Math.floor(h / 12));
      for (let y = 0; y < h; y += stepY) {
        for (let x = 0; x < w; x += stepX) {
          const d = ctx.getImageData(x, y, 1, 1).data;
          if (d[3] > 10 && !(d[0] >= 250 && d[1] >= 250 && d[2] >= 250)) return false;
        }
      }
      return true;
    } catch (_) { return false; }
  }

  const PROSE_TAGS = new Set([
    "P", "SPAN", "STRONG", "EM", "B", "I", "H1", "H2", "H3", "H4", "H5", "H6",
    "UL", "OL", "LI", "PRE", "CODE", "BLOCKQUOTE", "A", "TABLE", "THEAD", "TBODY", "TR", "TH", "TD"
  ]);
  const LAYOUT_PROPS = [
    "display", "flex-direction", "flex-wrap", "justify-content", "align-items",
    "gap", "row-gap", "column-gap", "grid-template-columns", "padding", "border-radius",
    "width", "height", "min-height", "max-width", "position", "opacity", "background-image"
  ];

  function extractRichHtml(root) {
    if (!root) return "";
    const canvasImgs = Array.from(root.querySelectorAll("canvas")).map((c) => {
      try { return isBlankCanvas(c) ? "" : c.toDataURL("image/png"); } catch (_) { return ""; }
    });
    const iframeFlags = Array.from(root.querySelectorAll("iframe")).map((f) => {
      const r = f.getBoundingClientRect();
      return r.width > 80 && r.height > 40;
    });
    const clone = root.cloneNode(true);
    const liveEls = [root, ...root.querySelectorAll("*")];
    const cloneEls = [clone, ...clone.querySelectorAll("*")];
    const total = Math.min(liveEls.length, cloneEls.length);

    for (let i = 0; i < total; i++) {
      const lEl = liveEls[i], cEl = cloneEls[i], tag = lEl.tagName;
      if (!tag) continue;
      if (tag === "SVG") { inlineSvgUses(lEl, cEl); continue; }
      if (["PATH", "CIRCLE", "RECT", "ELLIPSE", "LINE", "POLYLINE", "POLYGON", "TEXT", "TSPAN", "G", "DEFS", "USE"].includes(tag)) continue;
      const keepLang = tag === "CODE" ? (cEl.className.match(/language-[a-zA-Z0-9_-]+/)?.[0] || "") : "";
      cEl.removeAttribute("style");
      cEl.removeAttribute("class");
      if (keepLang) cEl.className = keepLang;
      try {
        const cs = window.getComputedStyle(lEl);
        const parts = [];
        if (PROSE_TAGS.has(tag)) {
          const fgLum = parseLuminance(cs.color);
          if (fgLum !== null && fgLum >= 0.35 && fgLum <= 0.85) parts.push(`color:${cs.color}`);
        } else {
          const disp = cs.display;
          const keepLayout = ["flex", "inline-flex", "grid", "inline-grid"].includes(disp) || (cs.backgroundImage && cs.backgroundImage !== "none");
          if (keepLayout) {
            for (const p of LAYOUT_PROPS) {
              const v = cs.getPropertyValue(p);
              if (!v || ["normal", "auto", "none", "0px", "start", "baseline", "stretch", "static", "1"].includes(v)) continue;
              parts.push(`${p}:${v}`);
            }
            if (disp.includes("flex") && cs.flexDirection === "row") parts.push("flex-wrap:wrap");
          }
          const bgLum = parseLuminance(cs.backgroundColor);
          if (bgLum !== null) {
            parts.push(bgLum > 0.45 ? "background-color:rgba(255,255,255,0.045)" : `background-color:${cs.backgroundColor}`);
          }
          if (parseFloat(cs.borderTopWidth) > 0 || parseFloat(cs.borderLeftWidth) > 0) {
            parts.push("border:1px solid rgba(255,255,255,0.12)");
          }
        }
        if (parts.length) cEl.setAttribute("style", parts.join(";"));
      } catch (_) {}
    }

    Array.from(clone.querySelectorAll("canvas")).forEach((c, idx) => {
      if (canvasImgs[idx]) {
        const img = document.createElement("img");
        img.src = canvasImgs[idx];
        c.replaceWith(img);
      } else {
        const note = document.createElement("div");
        note.setAttribute("style", "padding:8px 12px;border-radius:8px;background:rgba(99,102,241,0.1);border:1px dashed rgba(99,102,241,0.35);color:#c7d2fe;font-size:12px;margin:8px 0;");
        note.textContent = "📊 此处包含动态 Canvas 图表，请点右上角「↗ 原窗口」查看实时交互效果";
        c.replaceWith(note);
      }
    });

    Array.from(clone.querySelectorAll("iframe")).forEach((f, idx) => {
      if (iframeFlags[idx]) {
        const note = document.createElement("div");
        note.setAttribute("style", "padding:8px 12px;border-radius:8px;background:rgba(99,102,241,0.1);border:1px dashed rgba(99,102,241,0.35);color:#c7d2fe;font-size:12px;margin:8px 0;");
        note.textContent = "📊 此处包含原网页交互组件，请点右上角「↗ 原窗口」查看";
        f.replaceWith(note);
      } else f.remove();
    });

    stripUiChrome(clone);
    clone.querySelectorAll("*").forEach((el) => {
      for (const a of Array.from(el.attributes)) {
        const nm = a.name.toLowerCase();
        if (nm.startsWith("on") || nm === "srcdoc") el.removeAttribute(a.name);
        if ((nm === "href" || nm === "xlink:href") && /^\s*(javascript|data|vbscript):/i.test(a.value)) el.removeAttribute(a.name);
      }
      if (el.tagName === "A" && el.getAttribute("href")) { el.setAttribute("target", "_blank"); el.setAttribute("rel", "noopener noreferrer"); }
      if (el.tagName === "IMG" && el.getAttribute("src")) {
        try { el.setAttribute("src", new URL(el.getAttribute("src"), location.href).href); el.setAttribute("referrerpolicy", "no-referrer"); } catch (_) {}
      }
    });
    return clone.innerHTML.trim();
  }

  // 只认真正可见的元素（不像 findFirst 那样退回到隐藏模板），用于“是否仍在生成”判断
  function findVisible(selectors) {
    for (const sel of selectors) {
      for (const el of document.querySelectorAll(sel)) {
        const r = el.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) continue;
        const cs = getComputedStyle(el);
        if (cs.visibility === "hidden" || cs.display === "none" || Number(cs.opacity) === 0) continue;
        return el;
      }
    }
    return null;
  }

  const safe = (fn, dflt) => { try { return fn(); } catch (_) { return dflt; } };
  const lastText = (sels) => safe(() => { const n = findLastNode(sels); return n ? extractStructuredText(n) : ""; }, "");
  const lastRich = (sels) => {
    const n = safe(() => findLastNode(sels), null);
    if (!n) return { text: "", html: "" };
    const text = safe(() => extractStructuredText(n), (n.innerText || "").trim());
    let html = "";
    try { html = extractRichHtml(n); } catch (e) { html = ""; }
    return { text, html };
  };
  const lastPlain = (sels) => safe(() => { const n = findLastNode(sels); return n ? (n.innerText || n.textContent || "").trim() : ""; }, "");
  const inputHasText = (el) => !!el && ((el.value ?? el.innerText ?? "").trim().length > 0);

  // 额度/限流检测：只看提示条、弹窗和输入框附近，不扫正文（AI 回复里讨论 rate limit 不会误判）
  const QUOTA_REGEX = /(reached your (?:[\w.\- ]+ )?limit|hit your (?:[\w.\- ]+ )?limit|usage (?:limit|cap)|message limit|out of free messages|limit resets|rate limit|too many requests|quota exceeded|额度已用完|已达到.{0,12}上限|达到上限|用量上限|使用上限|请求过于频繁)/i;
  const BUSY_REGEX = /(服务器繁忙|server is busy|at capacity|overloaded)/i;
  const NOTICE_SELECTORS = ['[role="alert"]', '[role="status"]', '[aria-live="assertive"]', '[data-testid*="toast" i]', '[class*="toast" i]', '[class*="banner" i]', '[class*="snackbar" i]', 'mat-snack-bar-container', '[class*="limit" i]'];

  function noticeText(input) {
    const parts = [];
    for (const sel of NOTICE_SELECTORS) {
      for (const el of document.querySelectorAll(sel)) {
        const t = (el.innerText || "").trim();
        if (t && t.length < 800) parts.push(t);
      }
    }
    const form = input?.closest?.("form") || input?.parentElement?.parentElement?.parentElement;
    if (form) {
      const box = form.parentElement || form;
      const t = (box.innerText || "").trim();
      if (t && t.length < 1500) parts.push(t);
    }
    return parts.join("\n");
  }

  function parseCooldownSec(text) {
    const t = String(text || "");
    let m = t.match(/(?:in|after|约)\s*(\d+)\s*(hours?|hrs?|小时)/i) || t.match(/(\d+)\s*(hours?|小时)后/i);
    if (m) return Number(m[1]) * 3600;
    m = t.match(/(?:in|after|约)\s*(\d+)\s*(minutes?|mins?|分钟)/i) || t.match(/(\d+)\s*(分钟)后/i);
    if (m) return Number(m[1]) * 60;
    m = t.match(/(?:resets?|until|after|at|于)\s*(?:at\s*)?(\d{1,2}):(\d{2})\s*(am|pm)?/i);
    if (m) {
      let h = Number(m[1]); const min = Number(m[2]); const ap = (m[3] || "").toLowerCase();
      if (ap === "pm" && h < 12) h += 12;
      if (ap === "am" && h === 12) h = 0;
      const now = new Date(); const at = new Date(now); at.setHours(h, min, 0, 0);
      if (at <= now) at.setDate(at.getDate() + 1);
      return Math.round((at - now) / 1000) + 60;
    }
    return 0;
  }

  function detectQuota(input, replyText) {
    const notice = noticeText(input);
    const short = replyText && replyText.length < 400 ? replyText : "";
    const hay = `${notice}\n${short}`;
    if (QUOTA_REGEX.test(hay)) return { hit: true, kind: "quota", cooldownSec: parseCooldownSec(hay), detail: (hay.match(QUOTA_REGEX) || [""])[0] };
    if (BUSY_REGEX.test(hay)) return { hit: true, kind: "busy", cooldownSec: 300, detail: (hay.match(BUSY_REGEX) || [""])[0] };
    return { hit: false };
  }

  // ---------------------------------------------------------------------------
  // 登录账号标识提取（用于同账号去重）
  //
  // 隐私红线：只读页面**自身已经存在**的信息，绝不额外发请求、绝不触碰 cookie / token /
  // localStorage 里的凭据。取到的原始值在扩展本地先做 SHA-256，只上报前 8 位匿名指纹。
  // ---------------------------------------------------------------------------
  const EMAIL_RE = /[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/;

  function readAccountRaw(selectors) {
    for (const sel of selectors || []) {
      try {
        for (const el of document.querySelectorAll(sel)) {
          // 邮箱最稳：账号按钮/头像的 aria-label、title 里常带（中英文都要认）
          for (const a of [el.getAttribute("aria-label"), el.getAttribute("title")]) {
            const m = a && a.match(EMAIL_RE);
            if (m) return m[0];
          }
          const v = (el.getAttribute("data-user-id") || el.getAttribute("data-account-id") ||
                     el.getAttribute("href") || "").trim();
          if (v) return v.slice(0, 300);
          const m2 = (el.textContent || "").match(EMAIL_RE);
          if (m2) return m2[0];
          const txt = (el.textContent || "").trim();
          if (txt) return txt.slice(0, 300);
        }
      } catch (_) {}
    }
    // 头像 URL 兜底：同一账号的头像地址稳定（去掉易变的 query）
    for (const sel of ['img[alt*="avatar" i]', 'img[alt*="profile" i]', 'img[data-ogsr-fb]']) {
      try {
        const el = document.querySelector(sel);
        const src = (el && (el.getAttribute("src") || "")).trim();
        if (/^https?:/i.test(src)) return src.split("?")[0].slice(0, 300);
      } catch (_) {}
    }
    return "";
  }

  /** 平台侧的账号原始标识 → 尽量稳定（用户改昵称不该换号，所以优先 id/href/email 形态）。 */
  function accountRawFor(platform) {
    // 0) MAIN World 已采集到的稳定标识（net_hook.js → content.js 写回 window）
    const main = String(window.__WBR_MAIN_RAW || "").trim();
    if (main) return main.slice(0, 300);
    const cfg = ACCOUNT_SELECTORS[platform] || {};
    // 1) 页面自身注入的全局状态（Next.js / 各家前端都会挂）
    for (const path of cfg.globals || []) {
      try {
        const v = path.split(".").reduce((o, k) => (o == null ? o : o[k]), window);
        if (typeof v === "string" && v.trim()) return v.trim().slice(0, 300);
        if (v && typeof v === "object") {
          const id = v.id || v.user_id || v.userId || v.email || v.account_id;
          if (typeof id === "string" && id.trim()) return id.trim().slice(0, 300);
        }
      } catch (_) {}
    }
    // 2) DOM 兜底：头像容器 / 账号槽位上的 data-* 或 href
    return readAccountRaw(cfg.dom || []);
  }

  async function sha256Hex(text) {
    try {
      const buf = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(String(text)));
      return Array.from(new Uint8Array(buf)).map((b) => b.toString(16).padStart(2, "0")).join("");
    } catch (_) { return ""; }
  }

  /** 返回 { platform, account_fp, account_src }：fp 为空表示没识别出来（由 Router 走 tab 级去重）。 */
  async function accountFingerprint(platform, adapterName) {
    const raw = accountRawFor(adapterName);
    if (!raw) return { platform, account_fp: "", account_src: "none" };
    const hex = await sha256Hex(`${adapterName}|${raw}`);
    return { platform, account_fp: hex.slice(0, 16), account_src: "page" };
  }

  function findLastTurn(turnSels, replySels) {
    for (const sel of turnSels || []) {
      const nodes = document.querySelectorAll(sel);
      if (nodes && nodes.length > 0) return nodes[nodes.length - 1];
    }
    const r = findLastNode(replySels);
    return r ? (r.closest("article, model-response, [data-testid^='conversation-turn-']") || r.parentElement || r) : null;
  }

  function collectImages(turnSels, replySels) {
    const root = safe(() => findLastTurn(turnSels, replySels), null);
    if (!root) return [];
    const seen = new Set();
    const out = [];
    for (const img of root.querySelectorAll("img")) {
      const src = (img.currentSrc || img.getAttribute("src") || "").trim();
      if (!src || seen.has(src)) continue;
      const alt = (img.getAttribute("alt") || "").trim();
      if (/avatar|profile|favicon|emoji|logo/i.test(alt) || img.hasAttribute("data-ogsr-fb")) continue;
      const r = img.getBoundingClientRect();
      const nw = img.naturalWidth || 0, nh = img.naturalHeight || 0;
      const isGenUrl = /oaiusercontent|estuary\/content|backend-api\/files|googleusercontent|twimg|grok\.com\/|blob:/i.test(src);
      const big = (r.width >= 60 && r.height >= 60) || (nw >= 100 && nh >= 100) || isGenUrl;
      if (!big) continue;
      seen.add(src);
      out.push({ src, alt, width: Math.round(r.width || nw), height: Math.round(r.height || nh) });
      if (out.length >= 6) break;
    }
    return out;
  }

  function collectAllPageImages() {
    const seen = new Set();
    const out = [];
    for (const img of document.querySelectorAll("img")) {
      const src = (img.currentSrc || img.getAttribute("src") || "").trim();
      if (!src || seen.has(src)) continue;
      const alt = (img.getAttribute("alt") || "").trim();
      if (/avatar|profile|favicon|emoji|logo|cookielaw|powered_by/i.test(alt + " " + src) || img.hasAttribute("data-ogsr-fb")) continue;
      const r = img.getBoundingClientRect();
      const nw = img.naturalWidth || 0, nh = img.naturalHeight || 0;
      const isGenUrl = /oaiusercontent|estuary\/content|backend-api\/files|googleusercontent\.com\/(?!a\/)|twimg|grok\.com\/|blob:/i.test(src);
      const big = (r.width >= 60 && r.height >= 60) || (nw >= 100 && nh >= 100) || isGenUrl;
      if (!big) continue;
      seen.add(src);
      out.push({ src, alt, width: Math.round(r.width || nw), height: Math.round(r.height || nh) });
    }
    return out;
  }

  function mediaDiag(turnSels, replySels) {
    const root = safe(() => findLastTurn(turnSels, replySels), null);
    const turnImgs = root ? root.querySelectorAll("img").length : -1;
    const turnIframes = root ? root.querySelectorAll("iframe").length : -1;
    const turnSvgs = root ? root.querySelectorAll("svg").length : -1;
    const allImgs = collectAllPageImages();
    const tail = allImgs.length ? allImgs[allImgs.length - 1].src.slice(0, 70) : "none";
    return `turn=${root ? root.tagName : "null"} imgs=${turnImgs} svgs=${turnSvgs} ifr=${turnIframes} pageBigImgs=${allImgs.length} last=${tail}`;
  }

  function collectVisualSvgs(platform, turnSels, replySels) {
    const roots = [];
    const turn = safe(() => findLastTurn(turnSels, replySels), null);
    if (turn) roots.push(turn);
    if (platform === "claude") {
      document.querySelectorAll('[class*="artifact" i], [data-testid*="artifact" i]').forEach((el) => roots.push(el));
    }
    const out = [];
    const seen = new Set();
    for (const root of roots) {
      for (const svg of root.querySelectorAll("svg")) {
        const r = svg.getBoundingClientRect();
        if (r.width < 140 || r.height < 85) continue;
        const prims = svg.querySelectorAll("path, rect, circle, ellipse, line, polyline, polygon").length;
        if (prims < 3) continue;
        const clone = svg.cloneNode(true);
        inlineSvgUses(svg, clone);
        clone.querySelectorAll("script, foreignObject").forEach((n) => n.remove());
        const code = new XMLSerializer().serializeToString(clone);
        if (!code || seen.has(code)) continue;
        seen.add(code);
        out.push({ type: "artifact", kind: "svg", code });
        if (out.length >= 4) return out;
      }
    }
    return out;
  }

  function extractWeatherBlock(platform, turnSels, replySels) {
    const turn = safe(() => findLastTurn(turnSels, replySels), null);
    if (!turn) return null;
    const raw = (turn.innerText || "").replace(/\r\n/g, "\n").trim();
    if (!raw || raw.length > 5000) return null;
    // 识别 Gemini / Google 天气卡片语义结构（含城市、高低点、降水、逐小时预报）
    const hl = raw.match(/高点[:：]\s*(-?\d+)\s*低点[:：]\s*(-?\d+)(?:\s*降水[:：]\s*(\d+)%)?/);
    const hasTempHeader = /温度/.test(raw) && /降水概率/.test(raw) && /°C/.test(raw);
    if (!hl && !hasTempHeader) return null;
    const lines = raw.split("\n").map((x) => x.trim()).filter(Boolean);
    const locLine = lines.find((l) => /[•·]/.test(l) && l.length < 60) || lines[0] || "";
    const tempM = raw.match(/(?:^|\n)(-?\d{1,2})\s*\n?\s*°C/);
    const condM = raw.match(/°F\s*\n+([^\n]{1,16})/);
    const hourly = [];
    const hRe = /(\d{1,2}\s*(?:上午|下午)|(?:上午|下午)\s*\d{1,2}|\d{1,2}:00)\s*\n+(?:(\d{1,3}%)\s*\n+)?(-?\d{1,2})°/g;
    let hm;
    while ((hm = hRe.exec(raw))) {
      hourly.push({ time: hm[1].replace(/\s+/g, ""), rain: hm[2] || "", temp: Number(hm[3]) });
      if (hourly.length >= 12) break;
    }
    if (!tempM && !hl && hourly.length < 2) return null;
    const srcIdx = lines.findIndex((l) => /^(weathernews|weather\.com|accuweather|the weather channel)$/i.test(l));
    const cleanText = srcIdx >= 0 ? lines.slice(srcIdx + 1).join("\n\n").trim() : "";
    return {
      block: {
        type: "weather",
        location: locLine,
        temp: tempM ? Number(tempM[1]) : (hourly[0]?.temp ?? null),
        unit: "°C",
        condition: condM ? condM[1].trim() : "",
        high: hl ? Number(hl[1]) : null,
        low: hl ? Number(hl[2]) : null,
        rainProb: hl && hl[3] ? Number(hl[3]) : null,
        hourly,
        source: srcIdx >= 0 ? lines[srcIdx] : ""
      },
      cleanText
    };
  }

  function mk(cfg) {
    return {
      name: cfg.name,
      matchHost: cfg.matchHost,
      accountFingerprint: () => accountFingerprint(cfg.name, cfg.name),
      getInput: () => findFirst(cfg.input),
      send: (input) => clickWhenReady(cfg.sendBtn, input),
      isGenerating: () => !!findVisible(cfg.stop),
      getLastReply: () => lastText(cfg.reply),
      getLastReplyRich: () => lastRich(cfg.reply),
      getLastReplyImages: () => safe(() => collectImages(cfg.turn, cfg.reply), []),
      getAllPageImages: () => safe(() => collectAllPageImages(), []),
      getLastReplyMedia: () => safe(() => {
        const images = collectImages(cfg.turn, cfg.reply);
        const svgs = collectVisualSvgs(cfg.name, cfg.turn, cfg.reply);
        const w = extractWeatherBlock(cfg.name, cfg.turn, cfg.reply);
        const blocks = [];
        if (w && w.block) blocks.push(w.block);
        if (!w) blocks.push(...svgs);
        return { images, blocks, cleanText: (w && w.cleanText) || "", diag: mediaDiag(cfg.turn, cfg.reply) };
      }, { images: [], blocks: [], cleanText: "", diag: "err" }),
      getReplyCount: () => safe(() => { for (const s of cfg.reply) { const n = document.querySelectorAll(s).length; if (n) return n; } return 0; }, 0),
      getThinking: () => (cfg.thinking ? lastPlain(cfg.thinking) : ""),
      detectQuota: (input, replyText) => detectQuota(input, replyText),
      hasQuotaText: () => detectQuota(findFirst(cfg.input), "").hit
    };
  }

  const ACCOUNT_SELECTORS = {
    gemini: {
      // oPEP7c = 稳定邮箱；SNlM0e 每次会话都变，已弃用
      globals: ["WIZ_global_data.oPEP7c"],
      dom: ['a[href*="/u/"][data-ogsr-up]', 'img[data-ogsr-fb]', 'a[aria-label*="Google Account"]',
            'a[aria-label*="Google 账号"]', 'a[aria-label*="Google 帐号"]',
            'a[aria-label*="Google 帳號"]', '[data-user-id]']
    },
    chatgpt: {
      globals: ["__NEXT_DATA__.props.pageProps.user.id", "__NEXT_DATA__.props.pageProps.user.email"],
      dom: ['[data-testid="profile-button"]', 'button[aria-label*="account" i]', 'img[alt*="avatar" i]']
    },
    claude: {
      globals: ["__NEXT_DATA__.props.pageProps.account.uuid"],
      dom: ['[data-testid="user-menu-button"]', 'button[aria-label*="account" i]']
    },
    grok: {
      globals: ["__NEXT_DATA__.props.pageProps.user.id"],
      dom: ['a[href^="/i/user/"]', 'button[aria-label*="account" i]']
    },
    deepseek: {
      globals: ["__NEXT_DATA__.props.pageProps.user.id"],
      dom: ['[class*="userAvatar" i]', 'div[class*="avatar" i]']
    }
  };

  window.WBR_ACCOUNT_FP = accountFingerprint;
  window.WBR_ADAPTERS = {
    gemini: mk({
      name: "gemini",
      matchHost: (h) => h.includes("gemini.google.com"),
      input: ['div.ql-editor[contenteditable="true"]', 'rich-textarea div[contenteditable="true"]', 'div[contenteditable="true"][role="textbox"]'],
      sendBtn: ['button[aria-label*="Send"]', 'button[aria-label*="发送"]', 'button.send-button'],
      stop: ['button[aria-label*="Stop"]', 'button[aria-label*="停止"]', 'model-response .avatar_spinner', 'button.stop'],
      turn: ["model-response"],
      reply: ["model-response message-content", "model-response .markdown", "message-content", "model-response"],
      thinking: ["model-response model-thoughts", "model-thoughts", '[class*="thoughts-content"]']
    }),
    chatgpt: mk({
      name: "chatgpt",
      matchHost: (h) => h.includes("chatgpt.com") || h.includes("chat.openai.com"),
      input: ['div#prompt-textarea[contenteditable="true"]', 'div.ProseMirror[contenteditable="true"]', 'form div[contenteditable="true"]', 'div[contenteditable="true"][role="textbox"]', 'textarea#prompt-textarea', 'textarea'],
      sendBtn: ['button[data-testid="send-button"]', 'button#composer-submit-button', 'button[aria-label*="Send"]', 'button[aria-label*="发送"]', 'form button[type="submit"]'],
      stop: ['button[data-testid="stop-button"]', 'button[aria-label*="Stop" i]', 'button[aria-label*="停止"]', 'button[aria-label*="Cancel" i]'],
      turn: ['article[data-testid^="conversation-turn-"]', '[data-testid^="conversation-turn-"]', 'article', '[data-message-author-role="assistant"]'],
      reply: ['[data-message-author-role="assistant"] .markdown', '[data-message-author-role="assistant"]'],
      thinking: null
    }),
    claude: mk({
      name: "claude",
      matchHost: (h) => h.includes("claude.ai"),
      input: ['div.ProseMirror[contenteditable="true"]', 'div[contenteditable="true"][role="textbox"]'],
      sendBtn: ['button[aria-label*="Send"]', 'button[aria-label*="发送"]', 'button[type="submit"]'],
      stop: ['button[aria-label*="Stop"]', 'button[aria-label*="停止"]'],
      turn: ['[data-is-streaming]', 'div[data-test-render-count]', '.font-claude-response'],
      reply: ['[data-is-streaming] .font-claude-response', '[data-is-streaming] [class*="standard-markdown"]', '[class*="font-claude-response"]', '[data-is-streaming]'],
      thinking: null
    }),
    grok: mk({
      name: "grok",
      matchHost: (h) => h.includes("grok.com") || (h.includes("x.com") && location.pathname.startsWith("/i/grok")),
      input: ['textarea[aria-label*="Ask"]', 'textarea[placeholder*="Ask"]', 'textarea[placeholder*="问"]', 'div[contenteditable="true"][role="textbox"]', 'form textarea', 'textarea'],
      sendBtn: ['button[type="submit"]', 'button[aria-label*="Submit"]', 'button[aria-label*="Send"]', 'button[aria-label*="发送"]'],
      stop: ['button[aria-label*="Stop" i]', 'button[aria-label*="停止"]', 'button[aria-label*="Cancel" i]', 'button[aria-label*="中止"]'],
      turn: ['[data-testid="message-bubble"]', '.message-bubble', 'article'],
      reply: ['.response-content-markdown', '.message-bubble', '[class*="markdown"]'],
      thinking: ['[class*="thinking" i] [class*="markdown"]', '[class*="thinking-container" i]']
    }),
    deepseek: mk({
      name: "deepseek",
      matchHost: (h) => h.includes("chat.deepseek.com"),
      input: ["#chat-input", 'textarea[placeholder*="DeepSeek"]', "textarea"],
      sendBtn: ['div[role="button"][aria-disabled="false"] svg', 'button[aria-label*="Send"]', 'button[aria-label*="发送"]'],
      stop: ['button[aria-label*="Stop"]', 'button[aria-label*="停止"]', 'div[role="button"] svg rect'],
      turn: [".ds-message", ".ds-markdown"],
      reply: [".ds-markdown:not(.ds-think-content .ds-markdown)", ".ds-markdown", '[class*="markdown"]'],
      thinking: [".ds-think-content", '[class*="think-content"]', '[class*="thinking"]']
    })
  };

  window.WBR_PASTE_OR_TYPE = pasteOrTypeViaMain;
  window.WBR_INPUT_HAS_TEXT = inputHasText;
})();
