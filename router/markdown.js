(() => {
  function escapeHtml(s) {
    return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  function sanitizeRichHtml(rawHtml) {
    const doc = new DOMParser().parseFromString(String(rawHtml || ""), "text/html");
    doc.body.querySelectorAll("script,style,iframe,object,embed,foreignObject,noscript,textarea,input").forEach((n) => n.remove());
    doc.body.querySelectorAll("*").forEach((node) => {
      for (const a of Array.from(node.attributes)) {
        const nm = a.name.toLowerCase();
        if (nm.startsWith("on") || nm === "srcdoc") node.removeAttribute(a.name);
        if ((nm === "href" || nm === "xlink:href") && /^\s*(javascript|data|vbscript):/i.test(a.value)) {
          node.removeAttribute(a.name);
        }
      }
    });
    return doc.body.innerHTML;
  }

  function sanitizeSvg(rawSvg) {
    const doc = new DOMParser().parseFromString(String(rawSvg || ""), "image/svg+xml");
    const svg = doc.querySelector("svg");
    if (!svg || doc.querySelector("parsererror")) return "";
    svg.querySelectorAll("script,foreignObject,iframe,object,embed").forEach((n) => n.remove());
    svg.querySelectorAll("*").forEach((el) => {
      for (const a of Array.from(el.attributes)) {
        const nm = a.name.toLowerCase();
        if (nm.startsWith("on")) el.removeAttribute(a.name);
        if ((nm === "href" || nm === "xlink:href") && /^\s*(javascript|data|vbscript):/i.test(a.value)) el.removeAttribute(a.name);
      }
    });
    return new XMLSerializer().serializeToString(svg);
  }

  function hashKey(str) {
    let h = 2166136261;
    const s = String(str || "");
    for (let i = 0; i < s.length; i++) {
      h ^= s.charCodeAt(i);
      h = Math.imul(h, 16777619);
    }
    return "viz-" + (h >>> 0).toString(36) + "-" + s.length;
  }

  const vizStore = new Map();
  let resizeListenerBound = false;

  function ensureResizeListener() {
    if (resizeListenerBound || typeof window === "undefined") return;
    resizeListenerBound = true;
    window.addEventListener("message", (ev) => {
      const d = ev.data;
      if (!d || d.source !== "wbr-viz-resize" || !d.vizId) return;
      const frame = document.querySelector(`iframe.wbr-sandbox-frame[data-viz-id="${CSS.escape(d.vizId)}"]`);
      if (!frame) return;
      const h = Math.max(140, Math.min(860, Math.ceil(Number(d.height) || 260)));
      frame.style.height = `${h}px`;
    });
  }

  function buildSandboxDoc(rawHtml, vizId) {
    const baseStyle = `<style>
      html, body { margin: 0; padding: 12px; background: #121216; color: #e4e4e7;
        font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Inter", "PingFang SC", sans-serif;
        box-sizing: border-box; overflow-x: auto; }
      * { box-sizing: border-box; }
      svg, canvas { max-width: 100%; }
    </style>`;
    const resizeScript = `<script>
      (function(){
        var id = ${JSON.stringify(vizId)};
        function postH(){
          var h = Math.max(document.documentElement.scrollHeight || 0, document.body ? document.body.scrollHeight : 0);
          if (h > 0) parent.postMessage({ source: "wbr-viz-resize", vizId: id, height: h + 8 }, "*");
        }
        window.addEventListener("load", function(){ postH(); setTimeout(postH, 250); setTimeout(postH, 800); });
        if (typeof ResizeObserver !== "undefined") {
          new ResizeObserver(postH).observe(document.documentElement);
        }
        setTimeout(postH, 80);
      })();
    <\/script>`;
    const trimmed = String(rawHtml || "").trim();
    if (/<html[\s>]/i.test(trimmed)) {
      let out = trimmed;
      if (/<head[\s>]/i.test(out)) out = out.replace(/<head([^>]*)>/i, `<head$1>${baseStyle}`);
      else out = out.replace(/<html([^>]*)>/i, `<html$1><head>${baseStyle}</head>`);
      return /<\/body>/i.test(out) ? out.replace(/<\/body>/i, `${resizeScript}</body>`) : (out + resizeScript);
    }
    return `<!doctype html><html><head><meta charset="utf-8">${baseStyle}</head><body>${trimmed}${resizeScript}</body></html>`;
  }

  // ---------------------------------------------------------------------------
  // 原生 <Chart content={{...}}/> 矢量图表引擎（零依赖暗色 SVG：bar / line / area）
  // ---------------------------------------------------------------------------
  const CHART_COLORS = ["#6366f1", "#10b981", "#f59e0b", "#06b6d4", "#ec4899", "#a78bfa"];

  function renderNativeChart(jsonStr) {
    let cfg;
    try { cfg = JSON.parse(jsonStr); } catch (_) { return ""; }
    if (!cfg || !Array.isArray(cfg.data) || !cfg.data.length) return "";
    const type = String(cfg.chartType || cfg.type || "bar").toLowerCase();
    const xKey = cfg.xKey || Object.keys(cfg.data[0])[0];
    const series = Array.isArray(cfg.series) && cfg.series.length
      ? cfg.series
      : Object.keys(cfg.data[0]).filter((k) => k !== xKey && typeof cfg.data[0][k] === "number").map((k) => ({ dataKey: k, label: k }));
    if (!series.length) return "";

    const vals = [];
    cfg.data.forEach((d) => series.forEach((s) => { const v = Number(d[s.dataKey]); if (!Number.isNaN(v)) vals.push(v); }));
    if (!vals.length) return "";

    let minV = Math.min(...vals), maxV = Math.max(...vals);
    if (type === "bar" && minV > 0) minV = 0;
    if (minV === maxV) { minV = Math.min(0, minV - 1); maxV = maxV + 1; }
    const padRange = (maxV - minV) * 0.12;
    const yMin = type === "bar" && minV === 0 ? 0 : Math.floor(minV - padRange);
    const yMax = Math.ceil(maxV + padRange);
    const ySpan = Math.max(1e-6, yMax - yMin);

    const W = 560, H = 240, padL = 46, padR = 20, padT = 24, padB = 34;
    const plotW = W - padL - padR, plotH = H - padT - padB;
    const yOf = (v) => padT + plotH - ((v - yMin) / ySpan) * plotH;
    const n = cfg.data.length;

    const gridLines = [];
    for (let g = 0; g <= 4; g++) {
      const yv = yMin + (ySpan * g) / 4;
      const y = yOf(yv);
      const lbl = Math.abs(yv) >= 1000 ? `${(yv / 1000).toFixed(1)}k` : (Number.isInteger(yv) ? String(yv) : yv.toFixed(1));
      gridLines.push(`<line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" stroke="rgba(255,255,255,0.08)" stroke-dasharray="3,3"/>`);
      gridLines.push(`<text x="${padL - 8}" y="${(y + 4).toFixed(1)}" text-anchor="end" fill="#71717a" font-size="11">${escapeHtml(lbl)}</text>`);
    }

    const xLabels = [];
    const shapes = [];
    const stepX = plotW / Math.max(1, n);

    if (type === "bar") {
      const groupW = Math.min(stepX * 0.68, 64);
      const barW = Math.max(8, (groupW - (series.length - 1) * 4) / series.length);
      cfg.data.forEach((d, i) => {
        const cx = padL + stepX * (i + 0.5);
        xLabels.push(`<text x="${cx.toFixed(1)}" y="${H - 10}" text-anchor="middle" fill="#a1a1aa" font-size="11">${escapeHtml(String(d[xKey] ?? ""))}</text>`);
        series.forEach((s, si) => {
          const v = Number(d[s.dataKey]);
          if (Number.isNaN(v)) return;
          const col = s.color || CHART_COLORS[si % CHART_COLORS.length];
          const x = cx - groupW / 2 + si * (barW + 4);
          const y0 = yOf(Math.max(yMin, 0)), y1 = yOf(v);
          const top = Math.min(y0, y1), bh = Math.max(2, Math.abs(y0 - y1));
          const suf = s.valueSuffix || "";
          shapes.push(`<rect x="${x.toFixed(1)}" y="${top.toFixed(1)}" width="${barW.toFixed(1)}" height="${bh.toFixed(1)}" rx="5" fill="${col}" fill-opacity="0.9"><title>${escapeHtml(String(d[xKey] ?? ""))} · ${escapeHtml(s.label || s.dataKey)}: ${v}${escapeHtml(suf)}</title></rect>`);
          shapes.push(`<text x="${(x + barW / 2).toFixed(1)}" y="${(top - 6).toFixed(1)}" text-anchor="middle" fill="#e4e4e7" font-size="11" font-weight="600">${v}${escapeHtml(suf)}</text>`);
        });
      });
    } else {
      const xOf = (i) => (n === 1 ? padL + plotW / 2 : padL + (plotW * i) / (n - 1));
      cfg.data.forEach((d, i) => {
        xLabels.push(`<text x="${xOf(i).toFixed(1)}" y="${H - 10}" text-anchor="middle" fill="#a1a1aa" font-size="11">${escapeHtml(String(d[xKey] ?? ""))}</text>`);
      });
      series.forEach((s, si) => {
        const col = s.color || CHART_COLORS[si % CHART_COLORS.length];
        const suf = s.valueSuffix || "";
        const pts = [];
        cfg.data.forEach((d, i) => {
          const v = Number(d[s.dataKey]);
          if (!Number.isNaN(v)) pts.push({ x: xOf(i), y: yOf(v), v, lbl: String(d[xKey] ?? "") });
        });
        if (!pts.length) return;
        const poly = pts.map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" ");
        const area = `${padL},${yOf(yMin).toFixed(1)} ${poly} ${pts[pts.length - 1].x.toFixed(1)},${yOf(yMin).toFixed(1)}`;
        shapes.push(`<polygon points="${area}" fill="${col}" fill-opacity="${type === "area" ? "0.22" : "0.08"}"/>`);
        shapes.push(`<polyline fill="none" stroke="${col}" stroke-width="2.5" stroke-linejoin="round" stroke-linecap="round" points="${poly}"/>`);
        pts.forEach((p) => {
          shapes.push(`<circle cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="4.5" fill="#121216" stroke="${col}" stroke-width="2.5"><title>${escapeHtml(p.lbl)} · ${escapeHtml(s.label || s.dataKey)}: ${p.v}${escapeHtml(suf)}</title></circle>`);
          shapes.push(`<text x="${p.x.toFixed(1)}" y="${(p.y - 10).toFixed(1)}" text-anchor="middle" fill="#e4e4e7" font-size="11" font-weight="600">${p.v}${escapeHtml(suf)}</text>`);
        });
      });
    }

    const title = cfg.meta?.title || "";
    const desc = cfg.meta?.description || "";
    const legend = series.map((s, si) => {
      const col = s.color || CHART_COLORS[si % CHART_COLORS.length];
      return `<span class="wbr-chart-leg"><i style="background:${col}"></i>${escapeHtml(s.label || s.dataKey)}</span>`;
    }).join("");

    return `
      <div class="wbr-chart-card">
        ${(title || desc || legend) ? `<div class="wbr-chart-head">
          <div>${title ? `<div class="wbr-chart-title">${escapeHtml(title)}</div>` : ""}${desc ? `<div class="wbr-chart-desc">${escapeHtml(desc)}</div>` : ""}</div>
          <div class="wbr-chart-legend">${legend}</div>
        </div>` : ""}
        <div class="wbr-chart-svg-wrap">
          <svg viewBox="0 0 ${W} ${H}" width="100%" preserveAspectRatio="xMidYMid meet">
            ${gridLines.join("")}
            ${shapes.join("")}
            ${xLabels.join("")}
          </svg>
        </div>
      </div>`;
  }

  // ---------------------------------------------------------------------------
  // 原生 Widget UI 协议渲染（<box> / <row> / <grid> / <icon> / <badge> / <title> ...）
  // ---------------------------------------------------------------------------
  const ICON_EMOJI = {
    "cloud-sun": "⛅", "sun": "☀️", "cloud": "☁️", "cloud-rain": "🌧️", "cloud-drizzle": "🌦️",
    "cloud-snow": "❄️", "cloud-lightning": "⛈️", "wind": "💨", "droplets": "💧", "thermometer": "🌡️",
    "arrow-up": "↑", "arrow-down": "↓", "alert-triangle": "⚠️", "check": "✓", "check-circle": "✅",
    "info": "ℹ️", "clock": "🕒", "calendar": "📅", "sparkles": "✨", "bar-chart": "📊"
  };

  function parseAttrs(attrStr) {
    const out = {};
    const re = /([a-zA-Z0-9_-]+)(?:=(?:"([^"]*)"|'([^']*)'|\{([^}]*)\}))?/g;
    let m;
    while ((m = re.exec(attrStr || ""))) {
      const k = m[1];
      const v = m[2] ?? m[3] ?? m[4] ?? "true";
      out[k] = v;
    }
    return out;
  }

  function renderIconTag(attrs) {
    const nm = String(attrs.name || "").toLowerCase();
    const glyph = ICON_EMOJI[nm] || "";
    if (!glyph) return "";
    const szMap = { xs: "12px", sm: "14px", md: "16px", lg: "20px", xl: "26px", "2xl": "32px", "3xl": "40px" };
    const fs = szMap[attrs.size] || "16px";
    const col = attrs.color && attrs.color !== "secondary" ? attrs.color : "#a1a1aa";
    return `<span class="wbr-w-icon" style="font-size:${fs};color:${escapeHtml(col)}">${glyph}</span>`;
  }

  function renderWidgetOpen(tag, attrStr) {
    const t = tag.toLowerCase();
    const a = parseAttrs(attrStr);
    const gap = a.gap ? `gap:${Math.min(28, Number(a.gap) * 5 || 10)}px;` : "";
    const pad = a.padding ? `padding:${Math.min(28, Number(a.padding) * 5 || 10)}px;` : "";
    const radMap = { sm: "6px", md: "8px", lg: "10px", xl: "12px", "2xl": "14px", full: "99px" };
    const rad = a.radius ? `border-radius:${radMap[a.radius] || "10px"};` : "";
    const bg = a.background && /^(rgba?\(|#[0-9a-f]{3,8}$)/i.test(a.background.trim()) ? `background:${a.background.trim()};` : "";
    const flex = a.flex ? `flex:${escapeHtml(a.flex)};min-width:0;` : "";

    if (t === "box") {
      const bdr = a.border ? "border:1px solid rgba(255,255,255,0.12);" : "";
      return `<div class="wbr-w-box" style="${bdr}${rad}${pad}${gap}${bg}${flex}">`;
    }
    if (t === "row") {
      const ai = a.align === "center" ? "align-items:center;" : (a.align === "end" ? "align-items:flex-end;" : "");
      const jc = a.justify === "between" ? "justify-content:space-between;" : (a.justify === "center" ? "justify-content:center;" : "");
      return `<div class="wbr-w-row" style="${ai}${jc}${gap}">`;
    }
    if (t === "grid") {
      const cols = Math.max(1, Math.min(6, Number(a.columns) || 3));
      return `<div class="wbr-w-grid" style="grid-template-columns:repeat(${cols},minmax(0,1fr));${gap}">`;
    }
    if (t === "grid-item") return `<div class="wbr-w-grid-item">`;
    if (t === "badge") {
      const cls = a.color === "success" ? "ok" : (a.color === "warning" ? "warn" : (a.color === "danger" ? "err" : ""));
      return `<span class="wbr-w-badge ${cls}">`;
    }
    if (t === "title") {
      const sz = { sm: "14px", md: "16px", lg: "20px", xl: "24px", "2xl": "30px" }[a.size] || "18px";
      const tn = a.tabularNums ? "font-variant-numeric:tabular-nums;" : "";
      return `<div class="wbr-w-title" style="font-size:${sz};${tn}">`;
    }
    if (t === "text") {
      const sz = { xs: "11.5px", sm: "12.5px", md: "13.5px" }[a.size] || "13px";
      const col = a.color === "secondary" ? "color:#a1a1aa;" : "";
      return `<div class="wbr-w-text" style="font-size:${sz};${col}">`;
    }
    if (t === "caption") return `<div class="wbr-w-caption">`;
    if (t === "divider") return `<hr class="wbr-w-divider">`;
    if (t === "icon") return renderIconTag(a);
    return "";
  }

  function renderWidgetClose(tag) {
    const t = tag.toLowerCase();
    if (t === "badge") return "</span>";
    if (["box", "row", "grid", "grid-item", "title", "text", "caption"].includes(t)) return "</div>";
    return "";
  }

  function formatTabTablesInText(text) {
    const lines = text.split("\n");
    const out = [];
    let i = 0;
    while (i < lines.length) {
      if (lines[i].includes("\t") && !lines[i].trim().startsWith("<")) {
        const block = [];
        while (i < lines.length && lines[i].includes("\t") && !lines[i].trim().startsWith("<")) {
          block.push(lines[i].split("\t").map((c) => c.trim()));
          i++;
        }
        if (block.length >= 2 && block[0].length >= 2) {
          const hdr = block[0].map((c) => `<th>${escapeHtml(c)}</th>`).join("");
          const body = block.slice(1).map((r) => `<tr>${block[0].map((_, ci) => `<td>${escapeHtml(r[ci] ?? "")}</td>`).join("")}</tr>`).join("");
          out.push(`<div class="md-table-wrap"><table><thead><tr>${hdr}</tr></thead><tbody>${body}</tbody></table></div>`);
          continue;
        }
        out.push(...block.map((r) => r.join(" ")));
        continue;
      }
      out.push(lines[i]);
      i++;
    }
    return out.join("\n");
  }

  const WIDGET_TAG_RE = /<(\/?)(box|row|grid|grid-item|badge|icon|title|text|caption|divider)(\s+[^<>]*)?(\/?)>/gi;

  function renderArtifactCard(kind, rawText) {
    const vizId = hashKey(`${kind}|${rawText}`);
    vizStore.set(vizId, { kind, raw: rawText });
    const escCode = escapeHtml(rawText);
    if (kind === "svg") {
      const safeSvg = sanitizeSvg(rawText);
      if (!safeSvg) return "";
      return `<div class="wbr-viz-card" data-viz-id="${vizId}" data-viz-mode="preview"><div class="wbr-viz-bar"><span>✨ SVG 矢量图表</span><div class="wbr-viz-actions"><button type="button" class="btn-xs" data-action="viz-toggle">查看源码</button><button type="button" class="btn-xs" data-action="copy-code">复制代码</button></div></div><div class="wbr-viz-preview wbr-svg-host">${safeSvg}</div><pre class="wbr-viz-code" style="display:none"><code>${escCode}</code></pre></div>`;
    }
    if (kind === "html") {
      return `<div class="wbr-viz-card" data-viz-id="${vizId}" data-viz-mode="preview"><div class="wbr-viz-bar"><span>📊 交互图表 / 特效预览</span><div class="wbr-viz-actions"><button type="button" class="btn-xs" data-action="viz-toggle">查看源码</button><button type="button" class="btn-xs" data-action="viz-popout" data-id="${vizId}">↗ 新窗口</button><button type="button" class="btn-xs" data-action="copy-code">复制代码</button></div></div><div class="wbr-viz-preview"><iframe class="wbr-sandbox-frame" data-viz-id="${vizId}" sandbox="allow-scripts" loading="lazy"></iframe></div><pre class="wbr-viz-code" style="display:none"><code>${escCode}</code></pre></div>`;
    }
    return "";
  }

  function renderWeatherBlock(w) {
    if (!w || typeof w !== "object") return "";
    const cond = String(w.condition || "");
    const icon = /雷|电/.test(cond) ? "⛈️" : (/雨|阵雨/.test(cond) ? "🌧️" : (/雪/.test(cond) ? "❄️" : (/晴/.test(cond) && /云|阴/.test(cond) ? "⛅" : (/晴/.test(cond) ? "☀️" : "☁️"))));
    const stats = [];
    if (w.high != null) stats.push(`<div class="wbr-w-grid-item"><span class="wbr-w-icon" style="font-size:15px;color:#f59e0b">↑</span><div class="wbr-w-title" style="font-size:19px">${escapeHtml(String(w.high))}°</div><div class="wbr-w-caption">今日最高</div></div>`);
    if (w.low != null) stats.push(`<div class="wbr-w-grid-item"><span class="wbr-w-icon" style="font-size:15px;color:#38bdf8">↓</span><div class="wbr-w-title" style="font-size:19px">${escapeHtml(String(w.low))}°</div><div class="wbr-w-caption">今日最低</div></div>`);
    if (w.rainProb != null) stats.push(`<div class="wbr-w-grid-item"><span class="wbr-w-icon" style="font-size:15px;color:#60a5fa">🌧️</span><div class="wbr-w-title" style="font-size:19px">${escapeHtml(String(w.rainProb))}%</div><div class="wbr-w-caption">降水概率</div></div>`);
    let chartHtml = "";
    if (Array.isArray(w.hourly) && w.hourly.length >= 2) {
      chartHtml = renderNativeChart(JSON.stringify({
        chartType: "line",
        meta: { description: "逐小时气温趋势" },
        xKey: "time",
        series: [{ dataKey: "temp", label: "气温", valueSuffix: "°C", color: "#6366f1" }],
        data: w.hourly.map((h) => ({ time: h.time, temp: h.temp }))
      }));
    }
    return `
      <div class="wbr-weather-card">
        <div class="wbr-w-row" style="align-items:center;justify-content:space-between;gap:8px">
          <div class="wbr-weather-loc">${escapeHtml(w.location || "实时天气")}</div>
          <span class="wbr-w-badge ok">${escapeHtml(w.source || "实时数据")}</span>
        </div>
        <div class="wbr-w-row" style="align-items:center;gap:14px;margin:10px 0">
          <span class="wbr-w-icon" style="font-size:40px">${icon}</span>
          <div>
            ${w.temp != null ? `<div class="wbr-w-title" style="font-size:30px;font-variant-numeric:tabular-nums">${escapeHtml(String(w.temp))}${escapeHtml(w.unit || "°C")}</div>` : ""}
            ${cond ? `<div class="wbr-w-text" style="font-size:13.5px;color:#e4e4e7">${escapeHtml(cond)}</div>` : ""}
          </div>
        </div>
        ${stats.length ? `<div class="wbr-w-grid" style="grid-template-columns:repeat(${stats.length},minmax(0,1fr));gap:8px;margin:8px 0">${stats.join("")}</div>` : ""}
        ${chartHtml}
      </div>`;
  }

  function renderBlocks(blocks) {
    if (!Array.isArray(blocks) || !blocks.length) return "";
    return blocks.map((b) => {
      if (!b || typeof b !== "object") return "";
      if (b.type === "weather") return renderWeatherBlock(b);
      if (b.type === "chart") return renderNativeChart(JSON.stringify(b));
      if (b.type === "artifact") return renderArtifactCard(b.kind || "svg", b.code || "");
      if (b.type === "image" && b.url) return `<figure class="wbr-img-card"><img src="${escapeHtml(b.url)}" alt="${escapeHtml(b.alt || "AI 生成图片")}" data-action="zoom-img" loading="lazy"><a class="wbr-img-dl" href="${escapeHtml(b.url)}" download>⬇ 原图</a></figure>`;
      if (b.type === "markdown" && b.text) return renderMarkdown(b.text);
      return "";
    }).filter(Boolean).join("");
  }

  function parsePlainWeatherBlock(txt) {
    const s = String(txt || "");
    const hl = s.match(/高点[:：]\s*(-?\d+)\s*低点[:：]\s*(-?\d+)(?:\s*降水[:：]\s*(\d+)%)?/);
    const hasHdr = /温度/.test(s) && /降水概率/.test(s) && /°C/.test(s);
    if (!hl && !hasHdr) return null;
    const lines = s.split("\n").map((x) => x.trim()).filter(Boolean);
    const locLine = lines.find((l) => /[•·]/.test(l) && l.length < 60) || lines[0] || "";
    const tempM = s.match(/(?:^|\n)(-?\d{1,2})\s*\n?\s*°C/);
    const condM = s.match(/°F\s*\n+([^\n]{1,16})/);
    const hourly = [];
    const hRe = /(\d{1,2}\s*(?:上午|下午)|(?:上午|下午)\s*\d{1,2}|\d{1,2}:00)\s*\n+(?:(\d{1,3}%)\s*\n+)?(-?\d{1,2})°/g;
    let hm;
    while ((hm = hRe.exec(s))) {
      hourly.push({ time: hm[1].replace(/\s+/g, ""), rain: hm[2] || "", temp: Number(hm[3]) });
      if (hourly.length >= 12) break;
    }
    if (!tempM && !hl && hourly.length < 2) return null;
    const srcIdx = lines.findIndex((l) => /^(weathernews|weather\.com|accuweather|the weather channel)$/i.test(l));
    const tail = srcIdx >= 0 ? lines.slice(srcIdx + 1).join("\n\n") : "";
    const card = renderWeatherBlock({
      location: locLine,
      temp: tempM ? Number(tempM[1]) : (hourly[0]?.temp ?? null),
      unit: "°C",
      condition: condM ? condM[1].trim() : "",
      high: hl ? Number(hl[1]) : null,
      low: hl ? Number(hl[2]) : null,
      rainProb: hl && hl[3] ? Number(hl[3]) : null,
      hourly,
      source: srcIdx >= 0 ? lines[srcIdx] : "实时天气"
    });
    return { card, tail };
  }

  function renderInlineProtocols(rawText, streaming) {
    let txt = String(rawText || "");
    const tokens = [];
    const stash = (html) => { const key = `\uE000WBR${tokens.length}\uE001`; tokens.push(html); return key; };

    // -1) 控制台兜底识别 Gemini 竖排天气文本，直接映射为原生暗色天气卡片 + 逐小时温度折线图
    if (!streaming) {
      const pw = parsePlainWeatherBlock(txt);
      if (pw && pw.card) {
        txt = stash(pw.card) + (pw.tail ? `\n\n${pw.tail}` : "");
        return { text: txt, tokens };
      }
    }

    // 0) Claude <antArtifact ...>...</antArtifact> 内联图示块
    txt = txt.replace(/<antArtifact\b([^>]*)>([\s\S]*?)<\/antArtifact>/gi, (_m, attrStr, body) => {
      const a = parseAttrs(attrStr);
      const typ = String(a.type || "").toLowerCase();
      const trimmed = String(body || "").trim();
      const kind = (typ.includes("svg") || /^<svg[\s>]/i.test(trimmed)) ? "svg" : ((typ.includes("html") || /<(!doctype|html|canvas|svg|style|script|div)\b/i.test(trimmed)) ? "html" : "");
      const html = kind ? renderArtifactCard(kind, trimmed) : "";
      return html ? stash(html) : "";
    });

    // 1) <Chart content={{...}}/> 或 <Chart content={...}/>
    txt = txt.replace(/<Chart\s+content=\{\{([\s\S]*?)\}\}\s*\/?>/gi, (_m, json) => {
      const html = renderNativeChart(json);
      return html ? stash(html) : "";
    });
    txt = txt.replace(/<Chart\s+content=\{([\s\S]*?)\}\s*\/?>/gi, (_m, json) => {
      const html = renderNativeChart(json);
      return html ? stash(html) : "";
    });
    // 流式期间未闭合的 <Chart ...
    if (streaming) {
      txt = txt.replace(/<Chart\b[\s\S]*$/i, () => stash('<div class="wbr-chart-loading"><span class="dot pulse"></span> 正在接收图表数据…</div>'));
      // 隐藏流式末尾尚未打完的半截协议标签
      txt = txt.replace(/<\/?(?:box|row|grid|grid-item|badge|icon|title|text|caption|divider|Chart)[^<>]*$/i, "");
    }

    // 2) 若含 Widget 标签，将 Tab 表和 Widget 块一起转成原生暗色组件
    if (/<(?:box|row|grid|grid-item|badge|icon|title|text|caption|divider)\b/i.test(txt)) {
      txt = formatTabTablesInText(txt);
      const openStack = [];
      let rendered = "", lastIdx = 0;
      WIDGET_TAG_RE.lastIndex = 0;
      let m;
      while ((m = WIDGET_TAG_RE.exec(txt))) {
        const before = txt.slice(lastIdx, m.index);
        if (before) rendered += before;
        const isClose = m[1] === "/";
        const tag = m[2].toLowerCase();
        const attrStr = m[3] || "";
        const isSelf = m[4] === "/" || tag === "icon" || tag === "divider";
        if (isClose) {
          rendered += stash(renderWidgetClose(tag));
          const pos = openStack.lastIndexOf(tag);
          if (pos !== -1) openStack.splice(pos, 1);
        } else if (isSelf) {
          rendered += stash(renderWidgetOpen(tag, attrStr));
        } else {
          rendered += stash(renderWidgetOpen(tag, attrStr));
          openStack.push(tag);
        }
        lastIdx = WIDGET_TAG_RE.lastIndex;
      }
      rendered += txt.slice(lastIdx);
      while (openStack.length) rendered += stash(renderWidgetClose(openStack.pop()));
      txt = rendered;
    }

    return { text: txt, tokens };
  }

  function restoreTokens(html, tokens) {
    if (!tokens.length) return html;
    return html.replace(/\uE000WBR(\d+)\uE001/g, (_m, idx) => tokens[Number(idx)] || "");
  }

  function isVisualHtml(lang, raw) {
    const l = String(lang || "").toLowerCase();
    if (l === "svg") return "svg";
    if (l === "html" || l === "htm") {
      if (/<(svg|canvas|style|script|div|section|main|table|article|!doctype|html)\b/i.test(raw)) return "html";
    }
    return "";
  }

  function hasRichVisualBlocks(md) {
    const s = String(md || "");
    if (/<Chart\b/i.test(s) || /<box\b/i.test(s) || /<antArtifact\b/i.test(s) || /高点[:：]\s*-?\d+\s*低点[:：]\s*-?\d+/.test(s) || /!\[[^\]]*\]\((?:https?:\/\/|\/api\/media\/|data:image\/)/i.test(s)) return true;
    const lines = s.replace(/\r\n/g, "\n").split("\n");
    let i = 0;
    while (i < lines.length) {
      const m = lines[i].trim().match(/^```([a-zA-Z0-9_-]*)/);
      if (!m) { i++; continue; }
      const lang = (m[1] || "").toLowerCase();
      const buf = [];
      i++;
      while (i < lines.length && !/^```/.test(lines[i].trim())) { buf.push(lines[i]); i++; }
      const closed = i < lines.length;
      if (closed && isVisualHtml(lang, buf.join("\n"))) return true;
      i++;
    }
    return false;
  }

  function inlineMd(s) {
    let out = escapeHtml(s);
    out = out.replace(/!\[([^\]]*)\]\(((?:https?:\/\/|\/api\/media\/|data:image\/)[^\s)]+)\)/g,
      '<figure class="wbr-img-card"><img src="$2" alt="$1" data-action="zoom-img" loading="lazy"></figure>');
    out = out.replace(/`([^`\n]+)`/g, "<code>$1</code>");
    out = out.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
    out = out.replace(/\*([^*\n]+)\*/g, "<em>$1</em>");
    out = out.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
    return out;
  }

  function renderMarkdown(md, opts = {}) {
    const streaming = !!opts.streaming;
    const norm = String(md || "").replace(/\r\n/g, "\n");
    // 先保护代码块不被内联协议替换，仅对非代码块段执行内联协议解析
    const segs = norm.split(/(```[\s\S]*?(?:```|$))/g);
    const allTokens = [];
    const processed = segs.map((seg, idx) => {
      if (idx % 2 === 1) return seg;
      const r = renderInlineProtocols(seg, streaming);
      const offset = allTokens.length;
      allTokens.push(...r.tokens);
      return r.text.replace(/\uE000WBR(\d+)\uE001/g, (_m, k) => `\uE000WBR${offset + Number(k)}\uE001`);
    }).join("");

    const lines = processed.split("\n");
    const out = [];
    let i = 0;
    const isTableSep = (ln) => /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$/.test(ln);
    const splitRow = (ln) => ln.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => inlineMd(c.trim()));

    while (i < lines.length) {
      const ln = lines[i];
      const fence = ln.trim().match(/^```([a-zA-Z0-9_-]*)/);
      if (fence) {
        const langRaw = fence[1] || "";
        const lang = (langRaw || "text").toUpperCase();
        const rawLines = [];
        i++;
        while (i < lines.length && !/^```/.test(lines[i].trim())) { rawLines.push(lines[i]); i++; }
        const closed = i < lines.length;
        const rawText = rawLines.join("\n");
        const escCode = rawLines.map(escapeHtml).join("\n");
        const vizKind = isVisualHtml(langRaw, rawText);

        if (vizKind && closed) {
          const vizId = hashKey(`${vizKind}|${rawText}`);
          vizStore.set(vizId, { kind: vizKind, raw: rawText });
          if (vizKind === "svg") {
            const safeSvg = sanitizeSvg(rawText);
            if (safeSvg) {
              out.push(`
                <div class="wbr-viz-card" data-viz-id="${vizId}" data-viz-mode="preview">
                  <div class="wbr-viz-bar">
                    <span>✨ SVG 矢量图表</span>
                    <div class="wbr-viz-actions">
                      <button type="button" class="btn-xs" data-action="viz-toggle">查看源码</button>
                      <button type="button" class="btn-xs" data-action="copy-code">复制代码</button>
                    </div>
                  </div>
                  <div class="wbr-viz-preview wbr-svg-host">${safeSvg}</div>
                  <pre class="wbr-viz-code" style="display:none"><code>${escCode}</code></pre>
                </div>`);
              i++;
              continue;
            }
          } else if (vizKind === "html") {
            out.push(`
              <div class="wbr-viz-card" data-viz-id="${vizId}" data-viz-mode="preview">
                <div class="wbr-viz-bar">
                  <span>📊 交互图表 / 特效预览</span>
                  <div class="wbr-viz-actions">
                    <button type="button" class="btn-xs" data-action="viz-toggle">查看源码</button>
                    <button type="button" class="btn-xs" data-action="viz-popout" data-id="${vizId}">↗ 新窗口</button>
                    <button type="button" class="btn-xs" data-action="copy-code">复制代码</button>
                  </div>
                </div>
                <div class="wbr-viz-preview"><iframe class="wbr-sandbox-frame" data-viz-id="${vizId}" sandbox="allow-scripts" loading="lazy"></iframe></div>
                <pre class="wbr-viz-code" style="display:none"><code>${escCode}</code></pre>
              </div>`);
            i++;
            continue;
          }
        }

        if (streaming && !closed && /^(html|htm|svg)$/i.test(langRaw)) {
          out.push(`<div class="md-code-wrap wbr-viz-streaming"><div class="md-code-bar"><span>⚡ ${escapeHtml(lang)} · 实时生成中（闭合后自动渲染预览）</span><button type="button" class="btn-xs" data-action="copy-code">复制代码</button></div><pre><code>${escCode}</code></pre></div>`);
          i++;
          continue;
        }

        out.push(`<div class="md-code-wrap"><div class="md-code-bar"><span>${escapeHtml(lang)}</span><button type="button" class="btn-xs" data-action="copy-code">复制代码</button></div><pre><code>${escCode}</code></pre></div>`);
        i++;
        continue;
      }
      if (/^---+$/.test(ln.trim())) { out.push("<hr>"); i++; continue; }
      if (ln.includes("|") && i + 1 < lines.length && isTableSep(lines[i + 1])) {
        const hdr = splitRow(ln);
        i += 2;
        const rows = [];
        while (i < lines.length && lines[i].includes("|") && lines[i].trim()) { rows.push(splitRow(lines[i])); i++; }
        const ths = hdr.map((h) => `<th>${h}</th>`).join("");
        const trs = rows.map((r) => `<tr>${hdr.map((_, idx) => `<td>${r[idx] ?? ""}</td>`).join("")}</tr>`).join("");
        out.push(`<div class="md-table-wrap"><table><thead><tr>${ths}</tr></thead><tbody>${trs}</tbody></table></div>`);
        continue;
      }
      const hm = ln.match(/^(#{1,4})\s+(.+)$/);
      if (hm) { out.push(`<h${hm[1].length}>${inlineMd(hm[2])}</h${hm[1].length}>`); i++; continue; }
      if (/^>\s?/.test(ln)) {
        const q = [];
        while (i < lines.length && /^>\s?/.test(lines[i])) { q.push(inlineMd(lines[i].replace(/^>\s?/, ""))); i++; }
        out.push(`<blockquote>${q.join("<br>")}</blockquote>`);
        continue;
      }
      if (/^\s*[-*]\s+/.test(ln)) {
        const items = [];
        while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) { items.push(`<li>${inlineMd(lines[i].replace(/^\s*[-*]\s+/, ""))}</li>`); i++; }
        out.push(`<ul>${items.join("")}</ul>`);
        continue;
      }
      if (/^\s*\d+\.\s+/.test(ln)) {
        const items = [];
        while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) { items.push(`<li>${inlineMd(lines[i].replace(/^\s*\d+\.\s+/, ""))}</li>`); i++; }
        out.push(`<ol>${items.join("")}</ol>`);
        continue;
      }
      if (!ln.trim()) { i++; continue; }
      // 纯 token 行（图表 / Widget 标签）直接输出，不包 <p> 避免破坏块级嵌套
      if (/^(?:\uE000WBR\d+\uE001\s*)+$/.test(ln.trim())) {
        out.push(ln.trim());
        i++;
        continue;
      }
      const para = [];
      while (i < lines.length && lines[i].trim() && !/^(```|---+$|#{1,4}\s|>\s?|\s*[-*]\s+|\s*\d+\.\s+)/.test(lines[i])) {
        if (/^(?:\uE000WBR\d+\uE001\s*)+$/.test(lines[i].trim())) break;
        if (lines[i].includes("|") && i + 1 < lines.length && isTableSep(lines[i + 1])) break;
        para.push(inlineMd(lines[i]));
        i++;
      }
      if (para.length) out.push(`<p>${para.join("<br>")}</p>`);
    }
    return `<div class="md-body">${restoreTokens(out.join(""), allTokens)}</div>`;
  }

  function mountVisualBlocks(root) {
    if (!root) return;
    ensureResizeListener();
    root.querySelectorAll("iframe.wbr-sandbox-frame[data-viz-id]").forEach((frame) => {
      const id = frame.dataset.vizId;
      if (!id || frame.__wbrVizMounted === id) return;
      const entry = vizStore.get(id);
      if (!entry || entry.kind !== "html") return;
      frame.__wbrVizMounted = id;
      frame.srcdoc = buildSandboxDoc(entry.raw, id);
    });
  }

  function openVizPopout(vizId) {
    const entry = vizStore.get(vizId);
    if (!entry) return;
    const blob = new Blob([buildSandboxDoc(entry.raw, vizId)], { type: "text/html;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    window.open(url, "_blank", "noopener,noreferrer");
    setTimeout(() => URL.revokeObjectURL(url), 60000);
  }

  function formatStepOutput(raw) {
    const s = String(raw || "");
    if (!s.includes(" | ") && !s.includes(" || ")) return `<div class="step-item-res">${escapeHtml(s)}</div>`;
    const lines = s.replace(/ \|\| /g, "\n").split("\n").map((x) => x.trim()).filter(Boolean);
    const rows = lines.filter((l) => l.includes("|")).map((l) => l.split("|").map((c) => c.trim()));
    if (rows.length >= 1 && rows.every((r) => r.length === rows[0].length && r.length >= 2)) {
      const cols = rows[0].length;
      const ths = Array.from({ length: cols }, (_, i) => `<th>字段 ${i + 1}</th>`).join("");
      const trs = rows.map((r) => `<tr>${r.map((c) => `<td>${escapeHtml(c)}</td>`).join("")}</tr>`).join("");
      const extra = lines.filter((l) => !l.includes("|")).map((l) => `<div class="step-item-res">${escapeHtml(l)}</div>`).join("");
      return `${extra}<div class="md-table-wrap" style="margin-top:6px;"><table><thead><tr>${ths}</tr></thead><tbody>${trs}</tbody></table></div>`;
    }
    return `<div class="step-item-res">${escapeHtml(lines.join("\n"))}</div>`;
  }

  const SHADOW_CSS = `
    :host { display: block; width: 100%; min-width: 0; color: #e4e4e7; font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Inter", "PingFang SC", sans-serif; font-size: 14px; line-height: 1.72; }
    * { box-sizing: border-box; }
    .wbr-root { overflow-wrap: anywhere; width: 100%; }
    p { margin: 0 0 10px; } p:last-child { margin-bottom: 0; }
    strong, b { color: #ffffff; font-weight: 600; }
    h1, h2, h3, h4 { color: #ffffff; margin: 14px 0 8px; font-weight: 600; line-height: 1.4; }
    h1 { font-size: 17px; border-bottom: 1px solid rgba(255,255,255,0.1); padding-bottom: 6px; }
    h2 { font-size: 15.5px; border-bottom: 1px solid rgba(255,255,255,0.08); padding-bottom: 4px; }
    h3 { font-size: 14px; color: #c7d2fe; }
    ul, ol { margin: 6px 0 10px; padding-left: 20px; } li { margin: 4px 0; }
    hr { border: 0; border-top: 1px solid rgba(255,255,255,0.12); margin: 14px 0; }
    blockquote { margin: 10px 0; padding: 8px 14px; border-left: 3px solid #6366f1; background: rgba(99,102,241,0.08); border-radius: 0 8px 8px 0; color: #d4d4d8; }
    a { color: #818cf8; text-decoration: none; } a:hover { text-decoration: underline; }
    img { max-width: 100%; height: auto; border-radius: 10px; margin: 8px 0; display: block; border: 1px solid rgba(255,255,255,0.14); }
    svg { max-width: 100%; height: auto; vertical-align: middle; }
    table { width: 100%; border-collapse: collapse; margin: 12px 0; font-size: 12.5px; display: block; overflow-x: auto; border: 1px solid rgba(255,255,255,0.14); border-radius: 10px; }
    th, td { border-bottom: 1px solid rgba(255,255,255,0.08); border-right: 1px solid rgba(255,255,255,0.08); padding: 8px 11px; text-align: left; vertical-align: top; }
    th:last-child, td:last-child { border-right: 0; }
    th { background: rgba(255,255,255,0.06); color: #ffffff; font-weight: 600; white-space: nowrap; }
    tr:nth-child(even) td { background: rgba(255,255,255,0.02); }
    code { font-family: "SF Mono", "JetBrains Mono", ui-monospace, Menlo, monospace; font-size: 12.5px; background: rgba(255,255,255,0.08); color: #c7d2fe; padding: 2px 5px; border-radius: 5px; }
    .wbr-code-box { margin: 10px 0; border: 1px solid rgba(255,255,255,0.14); border-radius: 10px; overflow: hidden; background: #09090b; }
    .wbr-code-hdr { display: flex; justify-content: space-between; align-items: center; padding: 5px 12px; background: rgba(255,255,255,0.04); border-bottom: 1px solid rgba(255,255,255,0.08); font-size: 11px; color: #a1a1aa; font-family: "SF Mono", ui-monospace, monospace; }
    .wbr-copy-btn { background: rgba(255,255,255,0.08); color: #e4e4e7; border: 1px solid rgba(255,255,255,0.14); border-radius: 5px; padding: 2px 8px; font-size: 11px; cursor: pointer; }
    .wbr-copy-btn:hover { background: rgba(255,255,255,0.16); }
    pre { margin: 0; padding: 12px 14px; overflow-x: auto; font-family: "SF Mono", "JetBrains Mono", ui-monospace, Menlo, monospace; font-size: 12px; color: #e4e4e7; white-space: pre; background: transparent; }
    pre code { background: transparent; color: inherit; padding: 0; font-size: inherit; }
  `;

  function enhanceShadowCodeBlocks(root) {
    root.querySelectorAll("pre").forEach((pre) => {
      if (pre.parentElement?.classList.contains("wbr-code-box")) return;
      const codeEl = pre.querySelector("code");
      const lang = (codeEl?.className || "").match(/language-([a-zA-Z0-9_-]+)/)?.[1]?.toUpperCase() || "CODE";
      const box = document.createElement("div");
      box.className = "wbr-code-box";
      const hdr = document.createElement("div");
      hdr.className = "wbr-code-hdr";
      const lbl = document.createElement("span");
      lbl.textContent = lang;
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "wbr-copy-btn";
      btn.textContent = "复制代码";
      btn.onclick = () => {
        navigator.clipboard?.writeText((codeEl || pre).textContent || "");
        btn.textContent = "✓ 已复制";
        setTimeout(() => { btn.textContent = "复制代码"; }, 1500);
      };
      hdr.append(lbl, btn);
      pre.replaceWith(box);
      box.append(hdr, pre);
    });
  }

  function mountRichFrame(hostEl, rawHtml) {
    if (!hostEl || !rawHtml) return;
    if (hostEl.__wbrMountedHtml === rawHtml) return;
    hostEl.__wbrMountedHtml = rawHtml;
    const shadow = hostEl.shadowRoot || hostEl.attachShadow({ mode: "open" });
    const style = document.createElement("style");
    style.textContent = SHADOW_CSS;
    const body = document.createElement("div");
    body.className = "wbr-root";
    body.innerHTML = sanitizeRichHtml(rawHtml);
    enhanceShadowCodeBlocks(body);
    shadow.replaceChildren(style, body);
  }

  window.WBR_MD = {
    escapeHtml, sanitizeRichHtml, renderMarkdown, renderBlocks, formatStepOutput,
    mountRichFrame, hasRichVisualBlocks, mountVisualBlocks, openVizPopout
  };
})();
