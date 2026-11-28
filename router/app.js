(() => {
  const UI_TOKEN = window.__WBR_TOKEN__ || "";
  const { escapeHtml, renderMarkdown, renderBlocks, formatStepOutput, mountRichFrame, hasRichVisualBlocks, mountVisualBlocks, openVizPopout } = window.WBR_MD;
  const el = (id) => document.getElementById(id);
  const chatEl = el("chat"), msgListEl = el("msgList"), liveListEl = el("liveList");
  const workersEl = el("workers"), approvalsEl = el("approvals");
  const bridgeCardEl = el("bridgeCard"), tasksPanelEl = el("tasksPanel");
  const inputEl = el("input"), platformEl = el("platform"), agentSelectEl = el("agentSelect");
  const autoBridgeEl = el("autoBridge"), enterToSendEl = el("enterToSend");
  const modePillEl = el("modePill"), activeTaskPillEl = el("activeTaskPill");
  const modalBackdrop = el("modalBackdrop"), settingsBackdrop = el("settingsBackdrop");
  const autostartToggle = el("autostartToggle"), autostartLabel = el("autostartLabel"), autostartBadge = el("autostartBadge");

  const domHashes = new Map();
  const selectState = new WeakMap();
  const msgHtmlById = new Map(), msgTextById = new Map();
  let cachedTasks = [], cachedAgents = [], cachedDriverTypes = [], lastMessages = [];
  const liveStreams = new Map();      // request_id -> { ev, node, raf }
  let openTaskId = null, openTaskLogAfter = 0;

  async function apiFetch(url, opts = {}) {
    const headers = { ...(opts.headers || {}), "X-WBR-Token": UI_TOKEN };
    return fetch(url, { ...opts, headers });
  }

  function setHtmlIfChanged(node, key, hash, htmlBuilder) {
    if (!node || domHashes.get(key) === hash) return false;
    domHashes.set(key, hash);
    node.innerHTML = htmlBuilder();
    return true;
  }

  function bindSelectGuard(sel) {
    const st = { openUntil: 0, pending: null, lastHash: "" };
    selectState.set(sel, st);
    const markOpen = () => { st.openUntil = Date.now() + 8000; };
    const closeAndFlush = () => {
      st.openUntil = 0;
      if (st.pending) {
        const next = st.pending;
        st.pending = null;
        syncSelectOptions(sel, next);
      }
    };
    sel.addEventListener("pointerdown", markOpen);
    sel.addEventListener("keydown", (e) => {
      if (["Space", "Enter", "ArrowDown", "ArrowUp"].includes(e.code)) markOpen();
      else if (e.code === "Escape") closeAndFlush();
    });
    sel.addEventListener("change", closeAndFlush);
    sel.addEventListener("blur", closeAndFlush);
  }

  function syncSelectOptions(sel, items) {
    const st = selectState.get(sel);
    const hash = JSON.stringify(items);
    if (st && st.lastHash === hash) return;
    const curOpts = Array.from(sel.options);
    const sameValues = curOpts.length === items.length && curOpts.every((o, i) => o.value === items[i].value);
    if (sameValues) {
      curOpts.forEach((o, i) => {
        if (o.textContent !== items[i].label) o.textContent = items[i].label;
        const wantDis = !!items[i].disabled;
        if (o.disabled !== wantDis) o.disabled = wantDis;
      });
      if (st) st.lastHash = hash;
      return;
    }
    if (st && st.openUntil > Date.now()) {
      st.pending = items;
      return;
    }
    const prevVal = sel.value;
    sel.replaceChildren(...items.map((it) => {
      const opt = document.createElement("option");
      opt.value = it.value;
      opt.textContent = it.label;
      if (it.disabled) opt.disabled = true;   // 已停用节点：灰显不可选
      return opt;
    }));
    if (prevVal && items.some((it) => it.value === prevVal)) sel.value = prevVal;
    if (st) st.lastHash = hash;
  }

  bindSelectGuard(platformEl);
  bindSelectGuard(agentSelectEl);

  enterToSendEl.checked = localStorage.getItem("wbr_enter_send") !== "0";
  autoBridgeEl.checked = localStorage.getItem("wbr_auto_bridge") !== "0";
  function syncPrefs() {
    localStorage.setItem("wbr_enter_send", enterToSendEl.checked ? "1" : "0");
    localStorage.setItem("wbr_auto_bridge", autoBridgeEl.checked ? "1" : "0");
    inputEl.placeholder = enterToSendEl.checked
      ? "输入问题、开发需求或执行任务…（Enter 发送，Shift+Enter 换行）"
      : "输入问题、开发需求或执行任务…（Cmd/Ctrl + Enter 发送）";
    modePillEl.textContent = autoBridgeEl.checked ? "⚡ 自动派单已开启" : "💬 仅纯对话（已暂停派单）";
  }
  enterToSendEl.addEventListener("change", syncPrefs);
  autoBridgeEl.addEventListener("change", syncPrefs);
  syncPrefs();

  function fmtTime(iso) {
    const m = String(iso || "").match(/(\d{2}-\d{2})T(\d{2}:\d{2}:\d{2})/);
    return m ? `${m[1]} ${m[2]}` : (iso ? String(iso).slice(0, 19) : "-");
  }
  function fmtClock(iso) {
    const m = String(iso || "").match(/T(\d{2}:\d{2}:\d{2})/);
    return m ? m[1] : (iso ? String(iso).slice(11, 19) : "-");
  }
  function fmtDur(sec) {
    if (sec == null) return "";
    return sec < 60 ? `${sec}s` : `${Math.floor(sec / 60)}m${sec % 60}s`;
  }

  function renderStepsDetail(rep) {
    const steps = Array.isArray(rep?.step_results) ? rep.step_results : [];
    if (!steps.length) return "";
    return `<div class="step-list">${steps.map((s, idx) => `
      <div class="step-item">
        <div class="step-item-head">
          <span>${idx + 1}. ${escapeHtml(s.action || s.id || "执行步骤")}</span>
          <span class="badge ${s.ok ? "done" : "failed"}">${s.ok ? "OK" : `EXIT ${escapeHtml(s.exit_code ?? "ERR")}`}</span>
        </div>
        ${s.command ? `<div class="step-item-cmd">$ ${escapeHtml(s.command)}</div>` : ""}
        ${s.result ? formatStepOutput(s.result) : ""}
      </div>`).join("")}</div>`;
  }

  function renderBridgeReportCard(m) {
    const rep = m.meta?.report;
    const isFail = rep && (rep.status === "failed" || rep.status === "error");
    const statusText = !rep ? "已汇报" : (rep.status === "success" ? "✅ 验收交付" : (isFail ? "❌ 执行失败" : `⚠️ ${rep.status}`));
    const title = m.meta?.task_title || rep?.task_id || "任务执行报告";
    const agentName = m.meta?.agent_name || "本地 Agent";
    const reviewer = m.meta?.review_mode === "ai" && m.meta?.reviewer_platform
      ? `AI 审阅 (${String(m.meta.reviewer_platform).toUpperCase()})` : "结构化汇总";
    const timeStr = [m.meta?.created_at ? `下单 ${fmtClock(m.meta.created_at)}` : "", m.meta?.finished_at ? `完成 ${fmtClock(m.meta.finished_at)}` : ""].filter(Boolean).join(" · ");
    const stepsHtml = rep ? renderStepsDetail(rep) : "";
    const artHtml = m.meta?.artifacts_text ? `<div style="margin-top:8px;">${renderMarkdown(m.meta.artifacts_text)}</div>` : "";
    const rawJsonHtml = rep ? `<pre>${escapeHtml(JSON.stringify(rep, null, 2))}</pre>` : "";
    const mainBody = m.meta?.display_html
      ? `<div class="wbr-rich-host" data-msg-id="${escapeHtml(m.id)}"></div>`
      : renderMarkdown(m.text);

    return `
      <div class="report-card ${isFail ? "failed" : ""}">
        <div class="report-header">
          <div>
            <div class="report-title">${escapeHtml(title)}</div>
            <div class="report-sub">${escapeHtml(agentName)} · ${escapeHtml(reviewer)} · ${escapeHtml(rep?.task_id || "")}${timeStr ? ` · ${timeStr}` : ""}</div>
          </div>
          <div style="display:flex;align-items:center;gap:6px;flex-shrink:0;">
            <button type="button" class="btn-xs" data-action="copy-msg" data-id="${escapeHtml(m.id)}">复制报告</button>
            <span class="badge ${isFail ? "failed" : "done"}">${statusText}</span>
          </div>
        </div>
        <div class="report-body">
          ${mainBody}
          ${(stepsHtml || artHtml || rawJsonHtml) ? `
            <details class="report-details">
              <summary>查看原始执行步骤明细与 JSON 汇报${rep?.step_results?.length ? `（${rep.step_results.length} 步）` : ""}</summary>
              ${stepsHtml}${artHtml}${rawJsonHtml}
            </details>` : ""}
        </div>
      </div>`;
  }

  // 网页 AI 标签页状态：只翻显示文案，badge 的 class 仍用英文原值以保持配色
  const WORKER_STATE_LABEL = { READY: "就绪", BUSY: "生成中", COOLDOWN: "限额冷却中",
                               NEEDS_HUMAN: "需人工验证", ERROR: "出错" };
  const workerStateText = (st) => WORKER_STATE_LABEL[st] || st;

  function stageInfo(stage) {
    return {
      pending: "排队中", queued: "已派单 · 待接单", awaiting_approval: "高危拦截 · 待审批",
      running: "Agent 执行中", done: "已完成", failed: "失败"
    }[stage] || stage;
  }

  function renderTasks(tasks, reviewingCount) {
    cachedTasks = tasks || [];
    const activeCount = cachedTasks.filter((t) => ["running", "queued", "pending"].includes(t.stage)).length;
    const pillHtml = reviewingCount > 0
      ? `<span class="dot pulse"></span> AI 正在审阅整理 ${reviewingCount} 份汇报…`
      : (activeCount > 0 ? `<span class="dot pulse"></span> ${activeCount} 个任务推进中` : "空闲中");
    setHtmlIfChanged(activeTaskPillEl, "pill", pillHtml, () => pillHtml);

    const tHash = JSON.stringify(cachedTasks.map((t) => [t.task_id, t.stage, t.finished_at, Boolean(t.report), t.error]));
    setHtmlIfChanged(tasksPanelEl, "tasks", tHash, () => {
      if (!cachedTasks.length) return '<div class="muted-empty" style="text-align:center;padding:24px 8px;">暂无任务执行记录</div>';
      return cachedTasks.map((t, idx) => {
        const bars = [1, 2, 3, 4].map((n) => {
          if (t.stage === "done") return '<div class="step-bar done"></div>';
          if (t.stage === "failed") return `<div class="step-bar ${n <= 2 ? "done" : "fail"}"></div>`;
          if (t.stage === "awaiting_approval") return `<div class="step-bar ${n === 1 ? "fail" : ""}"></div>`;
          if (t.stage === "running") return `<div class="step-bar ${n === 1 ? "done" : (n <= 3 ? "active" : "")}"></div>`;
          if (t.stage === "pending") return '<div class="step-bar"></div>';
          return `<div class="step-bar ${n === 1 ? "warn" : ""}"></div>`;
        }).join("");
        const dur = fmtDur(t.duration_sec);
        const doneLabel = t.finished_at ? `完成 ${fmtClock(t.finished_at)}` : (t.stage === "running" ? "执行中..." : "待执行");
        const summary = t.report?.summary || (t.stage === "pending" && t.error ? `⏳ ${t.error}` : "") || t.objective || "";
        return `
          <div class="task-card" data-action="open-task" data-idx="${idx}">
            <div class="task-head">
              <div><div class="task-title">${escapeHtml(t.title || t.task_id)}</div><div class="task-id">${escapeHtml(t.agent_name || "Agent")} · ${escapeHtml(t.task_id)}</div></div>
              <span class="badge ${escapeHtml(t.stage)}">${escapeHtml(stageInfo(t.stage))}</span>
            </div>
            <div class="task-times"><span>下单 ${fmtTime(t.created_at)}</span><span>${doneLabel}${dur ? ` (${dur})` : ""}</span></div>
            <div><div class="stepper">${bars}</div><div class="step-labels"><span>派单</span><span>接单</span><span>执行</span><span>汇报</span></div></div>
            ${summary ? `<div class="task-summary">${escapeHtml(summary)}</div>` : ""}
          </div>`;
      }).join("");
    });
  }

  async function loadTaskLogs(reset) {
    if (!openTaskId) return;
    const box = el("taskLogBox");
    if (!box) return;
    if (reset) { openTaskLogAfter = 0; box.textContent = ""; }
    try {
      const r = await apiFetch(`/api/task/logs?task_id=${encodeURIComponent(openTaskId)}&after=${openTaskLogAfter}`);
      const d = await r.json();
      (d.logs || []).forEach((l) => { appendTaskLog(l.line, l.stream, l.ts); openTaskLogAfter = Math.max(openTaskLogAfter, l.id); });
      if (!box.textContent) box.textContent = "（暂无执行日志）";
    } catch (_) {}
  }
  function appendTaskLog(line, stream, ts) {
    const box = el("taskLogBox");
    if (!box) return;
    if (box.textContent === "（暂无执行日志）") box.textContent = "";
    const t = ts ? new Date(ts * 1000).toTimeString().slice(0, 8) : "";
    const div = document.createElement("div");
    div.className = `log-line ${stream || ""}`;
    div.textContent = `${t}  ${line}`;
    box.appendChild(div);
    if (box.scrollHeight - box.scrollTop - box.clientHeight < 80) box.scrollTop = box.scrollHeight;
  }

  function openTaskModal(idx) {
    const t = cachedTasks[idx];
    if (!t) return;
    openTaskId = t.task_id;
    el("modalTitle").textContent = t.title || t.task_id;
    el("modalSub").textContent = `${t.agent_name || "Agent"} · ${t.task_id} · 下单 ${fmtTime(t.created_at)} · 完成 ${fmtTime(t.finished_at)}`;
    const parts = [];
    if (t.report) {
      const r = t.report;
      if (r.summary) parts.push(`<div><b>执行结论</b><div style="margin-top:4px">${renderMarkdown(r.summary)}</div></div>`);
      parts.push(`<div><b>执行步骤明细</b>${renderStepsDetail(r) || '<div class="muted-empty">无步骤明细</div>'}</div>`);
      if (r.issues?.length) parts.push(`<div><b>异常记录</b><ul>${r.issues.map((x) => `<li>${escapeHtml(x)}</li>`).join("")}</ul></div>`);
      if (r.risks?.length) parts.push(`<div><b>风险提示</b><ul>${r.risks.map((x) => `<li>${escapeHtml(x)}</li>`).join("")}</ul></div>`);
      if (r.next_suggestions?.length) parts.push(`<div><b>后续建议</b><ul>${r.next_suggestions.map((x) => `<li>${escapeHtml(x)}</li>`).join("")}</ul></div>`);
      parts.push(`<details class="report-details"><summary>原始 JSON 数据</summary><pre>${escapeHtml(JSON.stringify(r, null, 2))}</pre></details>`);
    } else {
      if (t.objective) parts.push(`<div><b>任务目标</b><div style="color:var(--text-dim);margin-top:4px">${escapeHtml(t.objective)}</div></div>`);
      if (t.steps?.length) parts.push(`<div><b>计划步骤</b><pre>${escapeHtml(JSON.stringify(t.steps, null, 2))}</pre></div>`);
    }
    const actions = [];
    if (["pending", "queued", "running", "awaiting_approval"].includes(t.stage)) actions.push(`<button class="btn-xs reject" data-action="cancel-task" data-id="${escapeHtml(t.task_id)}">取消任务</button>`);
    if (t.stage === "failed") actions.push(`<button class="btn-xs" data-action="retry-task" data-id="${escapeHtml(t.task_id)}">重试</button>`);
    if (t.depends_on?.length) parts.unshift(`<div class="path-hint">依赖：${t.depends_on.map(escapeHtml).join("、")}</div>`);
    if (t.error && t.stage !== "done") parts.unshift(`<div class="dispatch-chip">⚠️ ${escapeHtml(t.error)}</div>`);
    parts.push(`<div><b>执行日志</b>${actions.length ? `<span style="float:right;display:flex;gap:6px;">${actions.join("")}</span>` : ""}<div class="task-log" id="taskLogBox"></div></div>`);
    el("modalBody").innerHTML = parts.join("");
    modalBackdrop.classList.add("open");
    loadTaskLogs(true);
  }

  function updateActiveAgentBadge(bridgeConnected = true) {
    const sub = el("agentPipelineSub");
    if (!sub) return;
    const agent = cachedAgents.find((a) => a.id === agentSelectEl.value) || cachedAgents[0];
    const name = agent ? agent.name : "Hermes Agent";
    // 去掉名称末尾的括号备注（如「Hermes（本机）」）与 Agent 后缀，胶囊里只留主体名
    const shortName = String(name)
      .replace(/\s*[（(][^）)]*[）)]\s*$/, "")
      .replace(/\s*Agent$/i, "")
      .trim() || name;
    const active = cachedTasks.filter((t) => ["running", "queued", "pending"].includes(t.stage) && (!agent || t.agent_id === agent.id)).length;
    const online = agent ? (agent.enabled !== false && agent._online !== false) : bridgeConnected;
    const state = !online ? "offline" : (active > 0 ? "busy" : "ok");
    const text = !online ? "离线" : (active > 0 ? `执行中 ${active} 项` : "在线");
    const dotCls = state === "ok" ? "ok" : (state === "busy" ? "pulse" : "err");
    const html = `<span class="dot ${dotCls}"></span><span class="pipeline-text">${escapeHtml(shortName)} · ${escapeHtml(text)}</span>`;
    setHtmlIfChanged(sub, "agentPipelineSub", `${state}|${html}`, () => html);
    // 状态同时挂到 class 上（绿/蓝/红边框），class 变更不走 innerHTML，避免闪烁
    sub.className = `brand-sub pipeline-pill ${state}`;
    sub.title = `${name}${agent?._location ? " · " + agent._location : ""}${agent?._status ? " · " + agent._status : ""}`;
  }

  function renderAgents(agents, bridgeConnected) {
    cachedAgents = agents || [];
    const enabled = cachedAgents.filter((a) => a.enabled !== false);
    const items = enabled.length
      ? enabled.map((a) => ({ value: String(a.id), label: `${a.name}${a.is_default ? " (默认)" : ""}` }))
      : [{ value: "hermes-default", label: "Hermes Agent" }];
    syncSelectOptions(agentSelectEl, items);
    updateActiveAgentBadge(bridgeConnected);
    const listHash = JSON.stringify(cachedAgents);
    setHtmlIfChanged(el("agentsList"), "agentsList", listHash, () => cachedAgents.map((a) => `
      <div class="setting-row">
        <div style="min-width:0;">
          <div style="font-weight:500;"><span class="dot ${a._online ? "ok" : "err"}"></span> ${escapeHtml(a.name)} ${a.is_default ? '<span class="badge READY">默认</span>' : ""} <span class="badge">${escapeHtml(a._label || a.type || "")}</span></div>
          <div style="font-size:11.5px;color:var(--text-muted);margin-top:2px;word-break:break-all;">${escapeHtml(a._status || "")}${a._location ? ` · ${escapeHtml(a._location)}` : ""}${a._active ? ` · 执行中 ${a._active}` : ""}</div>
        </div>
        <div style="display:flex;gap:6px;flex-shrink:0;">
          <button class="btn-xs" data-action="test-agent" data-id="${escapeHtml(a.id)}">🧪 测试</button>
          <button class="btn-xs" data-action="edit-agent" data-id="${escapeHtml(a.id)}">编辑</button>
          ${!a.is_default ? `<button class="btn-xs" data-action="default-agent" data-id="${escapeHtml(a.id)}">设为默认</button>` : ""}
          ${cachedAgents.length > 1 ? `<button class="btn-xs reject" data-action="delete-agent" data-id="${escapeHtml(a.id)}">移除</button>` : ""}
        </div>
      </div>`).join(""));
  }

  // ---------------- 测试连接（真模型探活 + 结构化归因） ----------------
  const KIND_LABEL = {
    ok: "✅ 连接正常", no_model: "⚠ 模型不可用", rate_limited: "⏳ 限流",
    quota_exhausted: "💳 额度/余额不足", auth_failed: "🔑 鉴权失败",
    empty_output: "🕳 无内容返回", unreachable: "🔌 服务不可达", http_error: "❌ 请求失败"
  };

  function renderTestResult(r) {
    const kind = r.kind || (r.ok ? "ok" : "http_error");
    const cls = r.ok ? "ok" : (kind === "rate_limited" ? "warn" : "err");
    const rows = [];
    if (r.location) rows.push(["位置", r.location]);
    if (r.model_id) rows.push(["模型", r.model_id]);
    if (r.latency_ms != null) rows.push(["耗时", `${r.latency_ms} ms`]);
    if (r.type) rows.push(["驱动", r.type]);
    if (r.reply_preview) rows.push(["模型回复", r.reply_preview]);
    const models = Array.isArray(r.models) ? r.models.map((m) => (m && (m.id || m.model || m.name)) || m).filter(Boolean) : [];
    return `
      <div class="test-result ${cls}">
        <div class="test-head">${escapeHtml(KIND_LABEL[kind] || kind)}${r.name ? ` · ${escapeHtml(r.name)}` : ""}</div>
        <div class="test-reason">${escapeHtml(r.reason || "")}</div>
        ${rows.length ? `<table class="test-table">${rows.map(([k, v]) =>
          `<tr><th>${escapeHtml(k)}</th><td>${escapeHtml(String(v))}</td></tr>`).join("")}</table>` : ""}
        ${models.length ? `<div class="test-models">可用模型（${models.length}）：${models.slice(0, 12).map((m) => `<code>${escapeHtml(String(m))}</code>`).join(" ")}${models.length > 12 ? " …" : ""}</div>` : ""}
        ${r.detail ? `<details class="test-detail"><summary>原始错误摘要</summary><pre>${escapeHtml(String(r.detail))}</pre></details>` : ""}
      </div>`;
  }

  async function runAgentTest(payload, btn) {
    const host = el("agentTestResult");
    if (host) host.innerHTML = '<div class="test-result"><div class="test-reason">正在探活（会真实调用一次模型）…</div></div>';
    const old = btn && btn.textContent;
    if (btn) { btn.disabled = true; btn.textContent = "测试中…"; }
    let r = {};
    try {
      const res = await apiFetch("/api/agents/test", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload || {})
      });
      r = await res.json();
    } catch (e) {
      r = { ok: false, kind: "http_error", reason: String(e) };
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = old; }
    }
    if (host) host.innerHTML = renderTestResult(r);
    return r;
  }

  function formBody() {
    const g = (id) => (el(id) ? el(id).value.trim() : "");
    const type = el("newAgentType").value || "watchpaths";
    const b = {
      id: g("newAgentId") || undefined, name: g("newAgentName"), role: g("newAgentRole"), type,
      target: g("newAgentTarget"), host: g("newAgentHost"), command: g("newAgentCommand"),
      cwd: g("newAgentCwd"), timeout_sec: Number(g("newAgentTimeout")) || undefined,
      concurrency: Number(g("newAgentConcurrency")) || undefined,
      capabilities: g("newAgentCaps"), notes: g("newAgentNotes"),
      enabled: true, is_default: el("newAgentDefault").checked
    };
    if (type === "hermes-api") {
      b.base_url = g("newAgentBaseUrl");
      b.api_key_source = el("newAgentKeySource").value || "manual";
      if (g("newAgentApiKey")) b.api_key = g("newAgentApiKey");
    }
    if (type === "dsh") b.profile = g("newAgentProfile") || "wbr";
    if (type === "dsh" || type === "hermes-api") b.model = g("newAgentModel");
    Object.keys(b).forEach((k) => { if (b[k] === "" || b[k] === undefined) delete b[k]; });
    return b;
  }

  // ---------------- Agent 表单（5 种驱动） ----------------
  const TYPE_HINTS = {
    watchpaths: { target: "协议桥目录（Hermes 的 WatchPaths 监听它的 tasks/01_queued），如 ~/Desktop/WebAI router/bridge", cmd: "" },
    file: { target: "信箱根目录：Router 写 inbox/，执行端认领到 claimed/，回写 outbox/R-<id>.json，可追加 logs/<id>.log", cmd: "" },
    cli: { target: "", cmd: "命令模板，prompt 默认经 stdin 传入；可用 {prompt_file} {prompt} {task_id}。例：claude -p --output-format stream-json --verbose --permission-mode acceptEdits ／ codex exec --json --skip-git-repo-check - ／ hermes -z \"$(cat)\"" },
    ssh: { target: "", cmd: "远端命令，prompt 经 stdin 传入。例：hermes -z \"$(cat)\" ／ claude -p --output-format stream-json --verbose" },
    dsh: { target: "", cmd: "派单进本机 DeepSeek Harness.app 的 Agent（ACP 协议，profile wbr 自带 chrome-use / computer-use / 搜索插件）；任务会出现在 DSH 的会话记录里" },
    "hermes-api": { target: "", cmd: "Hermes API Server：远程 Hermes 手填地址 + API Key；本机 Hermes 可选“自动获取本机 ~/.hermes/.env”" },
    ws: { target: "", cmd: "在远端运行：python3 wbr_agent.py --router ws://<Router>:18865/agent --token <token> --agent-id <id> --command '<本机命令>'（未登记的 id 首次连上会自动登记）" }
  };
  function syncAgentFormType() {
    const t = el("newAgentType").value || "watchpaths";
    document.querySelectorAll("[data-for]").forEach((n) => { n.style.display = n.dataset.for.split(" ").includes(t) ? "" : "none"; });
    el("newAgentTarget").placeholder = TYPE_HINTS[t]?.target || "目录绝对路径";
    el("agentCmdHint").textContent = TYPE_HINTS[t]?.cmd || TYPE_HINTS[t]?.target || "";
  }
  function fillAgentTypes() {
    const sel = el("newAgentType");
    const items = cachedDriverTypes.length ? cachedDriverTypes : [{ value: "watchpaths", label: "WatchPaths 协议桥" }];
    if (sel.options.length !== items.length) {
      const cur = sel.value;
      sel.replaceChildren(...items.map((it) => { const o = document.createElement("option"); o.value = it.value; o.textContent = it.label; return o; }));
      if (cur) sel.value = cur;
      syncAgentFormType();
    }
  }
  function resetAgentForm() {
    ["newAgentId", "newAgentName", "newAgentRole", "newAgentTarget", "newAgentHost", "newAgentCommand", "newAgentCwd", "newAgentBaseUrl", "newAgentApiKey", "newAgentProfile", "newAgentModel", "newAgentTimeout", "newAgentConcurrency", "newAgentCaps", "newAgentNotes"].forEach((id) => { el(id).value = ""; });
    el("newAgentDefault").checked = false;
    el("agentFormTitle").textContent = "+ 连接新的执行 Agent";
    syncAgentFormType();
  }
  function editAgent(id) {
    const a = cachedAgents.find((x) => x.id === id);
    if (!a) return;
    el("newAgentId").value = a.id;
    el("newAgentName").value = a.name || "";
    el("newAgentRole").value = a.role || "";
    el("newAgentType").value = a.type || "watchpaths";
    el("newAgentTarget").value = a.target || "";
    el("newAgentHost").value = a.host || "";
    el("newAgentCommand").value = a.command || "";
    el("newAgentCwd").value = a.cwd || "";
    el("newAgentBaseUrl").value = a.base_url || "";
    el("newAgentKeySource").value = a.api_key_source || "manual";
    el("newAgentApiKey").value = "";
    el("newAgentApiKey").placeholder = a._has_key ? "API Key 已保存（留空保持不变）" : "API Key";
    el("newAgentProfile").value = a.profile || "";
    el("newAgentModel").value = a.model || "";
    el("newAgentTimeout").value = a.timeout_sec || "";
    el("newAgentConcurrency").value = a.concurrency || "";
    el("newAgentCaps").value = (a.capabilities || []).join(", ");
    el("newAgentNotes").value = a.notes || "";
    el("newAgentDefault").checked = !!a.is_default;
    el("agentFormTitle").textContent = `编辑 Agent：${a.name}`;
    syncAgentFormType();
  }

  function renderChat(messages) {
    const hash = JSON.stringify(messages.map((m) => [m.id, m.role, m.meta?.dispatch_status, m.meta?.task_id, m.meta?.partial, (m.meta?.display_text ?? m.text ?? "").length, Boolean(m.meta?.display_html), (m.meta?.images || []).length, (m.meta?.blocks || []).length]));
    lastMessages = messages;
    if (!setHtmlIfChanged(msgListEl, "chat", hash, () => {
      if (!messages.length) return msgListEl.innerHTML;
      msgHtmlById.clear();
      msgTextById.clear();
      return messages.map((m) => {
        if (m.meta?.display_html) msgHtmlById.set(m.id, m.meta.display_html);
        const bodyText = m.meta?.display_text !== undefined ? m.meta.display_text : m.text;
        msgTextById.set(m.id, bodyText || m.text || "");
        if (m.role === "bridge") return `<div class="msg-wrap bridge">${renderBridgeReportCard(m)}</div>`;
        const metaParts = [];
        if (m.role === "assistant" && m.meta?.platform) metaParts.push(`${String(m.meta.platform).toUpperCase()} · ${m.meta.worker_id || ""}`);
        if (m.ts) metaParts.push(m.ts.slice(11, 19));
        const focusBtn = (m.role === "assistant" && m.meta?.worker_id)
          ? `<button class="btn-xs" style="padding:1px 6px;font-size:10px;" data-action="focus-tab" data-id="${escapeHtml(m.meta.worker_id)}">↗ 原窗口</button>` : "";
        const copyBtn = m.role === "assistant"
          ? `<button type="button" class="btn-xs" style="padding:1px 6px;font-size:10px;" data-action="copy-msg" data-id="${escapeHtml(m.id)}">复制</button>` : "";
        const thinkHtml = (m.role === "assistant" && m.meta?.thinking)
          ? `<details class="think-box"><summary>💭 深度思考过程（${m.meta.thinking.length} 字）</summary><div class="think-body">${escapeHtml(m.meta.thinking)}</div></details>` : "";
        if (m.role === "assistant" && (m.meta?.dispatch_status === "queued" || m.meta?.dispatch_status === "awaiting_approval")) {
          const isWait = m.meta.dispatch_status === "awaiting_approval";
          const tl = Array.isArray(m.meta.tasks) && m.meta.tasks.length > 1
            ? `<div class="multi-tasks">${m.meta.tasks.map((t) => `<div>• <strong>${escapeHtml(t.agent_name)}</strong>：${escapeHtml(t.title)}（${t.steps_count} 步）<span class="task-id">${escapeHtml(t.task_id)}</span></div>`).join("")}</div>` : "";
          return `
            <div class="msg-wrap assistant">
              <div class="msg-meta"><span>${escapeHtml(metaParts.join(" · "))}</span><span class="msg-tag ${isWait ? "warn" : "task"}">${isWait ? "高危待批" : "已派单"}</span>${focusBtn}</div>
              <div class="dispatch-plan-card">
                <div class="dispatch-plan-head">
                  <span>${isWait ? "🛑" : "🚀"} 已派发给 <strong>${escapeHtml(m.meta.agent_name || "本地 Agent")}</strong>：${escapeHtml(m.meta.task_title || m.meta.task_id)}（${m.meta.steps_count || 0} 步）${m.meta.tasks?.length > 1 ? ` 等 ${m.meta.tasks.length} 个任务` : ""}</span>
                  <span class="task-id">${escapeHtml(m.meta.task_id || "")}</span>
                </div>${tl}${thinkHtml}
                <details><summary>展开 AI 规划思路</summary><div style="margin-top:6px;">${renderMarkdown(bodyText)}</div></details>
              </div>
            </div>`;
        }
        let tagHtml = "", errChip = "";
        if (m.meta?.dispatch_status === "parse_error") {
          tagHtml = '<span class="msg-tag err">任务异常</span>';
          errChip = `<div class="dispatch-chip">⚠️ 任务解析失败：${escapeHtml(m.meta.dispatch_error || "")}</div>`;
        } else if (m.role === "assistant" && m.meta?.dispatch_status === "chat_only") {
          tagHtml = '<span class="msg-tag chat">对话</span>';
        }
        if (m.meta?.partial) tagHtml += '<span class="msg-tag warn" title="网页端长时间无进展，已先交回现有内容；完整回复到达后会自动替换">部分回复</span>';
        if (m.meta?.late) tagHtml += '<span class="msg-tag warn" title="来自已被切换掉的标签页，未自动派单">迟到回复</span>';
        const imgs = Array.isArray(m.meta?.images) ? m.meta.images : [];
        const blocks = Array.isArray(m.meta?.blocks) ? m.meta.blocks : [];
        const mediaHtml = imgs.length ? `<div class="wbr-media-gallery">${imgs.map((im) => `<figure class="wbr-img-card"><img src="${escapeHtml(im.url)}" alt="${escapeHtml(im.alt || "AI 生成图片")}" data-action="zoom-img" loading="lazy"><a class="wbr-img-dl" href="${escapeHtml(im.url)}" download>⬇ 原图</a></figure>`).join("")}</div>` : "";
        const blocksHtml = blocks.length ? `<div class="wbr-blocks-host">${renderBlocks(blocks)}</div>` : "";
        const useNativeViz = m.role === "assistant" && (hasRichVisualBlocks(bodyText) || imgs.length > 0 || blocks.length > 0);
        const contentHtml = (m.role === "assistant" && m.meta?.display_html && !useNativeViz)
          ? `<div class="wbr-rich-host" data-msg-id="${escapeHtml(m.id)}"></div>`
          : ((m.role === "user" || m.role === "system") ? escapeHtml(bodyText) : renderMarkdown(bodyText));
        return `
          <div class="msg-wrap ${escapeHtml(m.role)}">
            ${(metaParts.length || tagHtml) && m.role !== "system" ? `<div class="msg-meta"><span>${escapeHtml(metaParts.join(" · "))}</span>${tagHtml}${focusBtn}${copyBtn}</div>` : ""}
            <div class="bubble">${thinkHtml}${mediaHtml}${blocksHtml}${contentHtml}${errChip}</div>
          </div>`;
      }).join("");
    })) return;
    chatEl.querySelectorAll(".wbr-rich-host").forEach((host) => {
      mountRichFrame(host, msgHtmlById.get(host.dataset.msgId));
    });
    mountVisualBlocks(msgListEl);
    pruneLive();
    if (messages.length) chatEl.scrollTop = chatEl.scrollHeight;
  }

  // ---------------- 实时流式气泡 ----------------
  function pruneLive() {
    for (const [rid, st] of liveStreams) {
      const landed = lastMessages.some((m) => m.meta?.request_id === rid && (m.role === "assistant" || m.role === "bridge"));
      if (landed || st.ended) { st.node.remove(); liveStreams.delete(rid); }
    }
  }
  function cutEnvelope(txt, cipher) {
    const m = String(txt || "").match(/(?:```[a-zA-Z0-9_-]*[ \t]*\r?\n)?(?:<<<|===)HERMES_EXEC/);
    return !m ? { body: txt || "", env: false } : { body: txt.slice(0, m.index), env: true };
  }
  function renderLive(rid) {
    const st = liveStreams.get(rid);
    if (!st) return;
    st.raf = 0;
    const ev = st.ev;
    const nearBottom = chatEl.scrollHeight - chatEl.scrollTop - chatEl.clientHeight < 120;
    const { body, env } = cutEnvelope(ev.answer, ev.cipher);
    const think = ev.thinking || "";
    const isReview = ev.kind === "review";
    st.node.querySelector(".live-who").textContent = `${String(ev.platform || "").toUpperCase()}${ev.browser ? " · " + ev.browser : ""}${isReview ? " · 审阅汇报" + (ev.task_title ? "：" + ev.task_title : "") : ""}`;
    const tb = st.node.querySelector(".think-box");
    if (think) {
      tb.style.display = "";
      tb.querySelector(".think-body").textContent = think;
      tb.querySelector("summary").textContent = body ? `💭 深度思考过程（${think.length} 字）` : `💭 正在深度思考…（${think.length} 字）`;
      if (!body && !st.userToggled) tb.open = true;
      if (body && !st.userToggled && !st.autoClosed) { tb.open = false; st.autoClosed = true; }
      const tbody = tb.querySelector(".think-body");
      tbody.scrollTop = tbody.scrollHeight;
    } else tb.style.display = "none";
    const bodyEl = st.node.querySelector(".live-body");
    // 保留流式期间已闭合挂载的沙盒预览节点，避免后续文字继续流式输出时 iframe 反复重载闪烁
    const existingCards = new Map();
    bodyEl.querySelectorAll(".wbr-viz-card[data-viz-id]").forEach((c) => existingCards.set(c.dataset.vizId, c));
    bodyEl.innerHTML = body ? renderMarkdown(body, { streaming: true }) : (think ? "" : '<span class="typing"><i></i><i></i><i></i></span>');
    if (existingCards.size) {
      bodyEl.querySelectorAll(".wbr-viz-card[data-viz-id]").forEach((fresh) => {
        const prev = existingCards.get(fresh.dataset.vizId);
        if (prev) fresh.replaceWith(prev);
      });
    }
    mountVisualBlocks(bodyEl);
    st.node.querySelector(".live-env").style.display = env ? "" : "none";
    if (nearBottom) chatEl.scrollTop = chatEl.scrollHeight;
  }
  function onStream(ev) {
    let st = liveStreams.get(ev.request_id);
    if (!st) {
      const node = document.createElement("div");
      node.className = "msg-wrap assistant live";
      node.innerHTML = `
        <div class="msg-meta"><span class="live-who"></span><span class="msg-tag live-tag"><span class="dot pulse"></span> 实时生成中 <span class="live-elapsed"></span></span></div>
        <div class="bubble">
          <details class="think-box" style="display:none"><summary></summary><div class="think-body"></div></details>
          <div class="live-body"></div>
          <div class="dispatch-chip live-env" style="display:none">⚙️ 正在生成执行任务单…</div>
        </div>`;
      node.querySelector(".think-box").addEventListener("toggle", (e) => { if (e.isTrusted) st.userToggled = true; });
      liveListEl.appendChild(node);
      st = { ev, node, raf: 0, started: ev.started_at ? ev.started_at * 1000 : Date.now() };
      liveStreams.set(ev.request_id, st);
    }
    if ((ev.seq || 0) < (st.ev.seq || 0) && st.ev.worker_id === ev.worker_id) return;
    st.ev = ev;
    st.ended = false;
    if (!st.raf) st.raf = requestAnimationFrame(() => renderLive(ev.request_id));
  }
  setInterval(() => {
    for (const st of liveStreams.values()) {
      const e = st.node.querySelector(".live-elapsed");
      if (e) e.textContent = `${Math.round((Date.now() - st.started) / 1000)}s`;
    }
  }, 1000);

  let refreshTimer = null;
  function scheduleRefresh(delay = 120) {
    if (refreshTimer) return;
    refreshTimer = setTimeout(() => { refreshTimer = null; refresh(); }, delay);
  }
  function connectEvents() {
    let es;
    try { es = new EventSource(`/api/events?token=${encodeURIComponent(UI_TOKEN)}`); } catch (_) { return setTimeout(connectEvents, 3000); }
    const dot = el("sseDot");
    es.onopen = () => { if (dot) { dot.className = "dot ok"; dot.title = "实时推送已连接"; } };
    es.onerror = () => { if (dot) { dot.className = "dot err"; dot.title = "实时推送重连中（轮询兜底）"; } };
    es.onmessage = (m) => {
      let ev;
      try { ev = JSON.parse(m.data); } catch (_) { return; }
      if (ev.type === "stream") onStream(ev);
      else if (ev.type === "stream_end") { const st = liveStreams.get(ev.request_id); if (st) st.ended = true; scheduleRefresh(60); }
      else if (ev.type === "state_changed") scheduleRefresh();
      else if (ev.type === "task_log" && ev.task_id === openTaskId) appendTaskLog(ev.line, ev.stream, ev.ts);
    };
  }

  async function refresh() {
    try {
      const res = await apiFetch("/api/state");
      if (!res.ok) return;
      const data = await res.json();
      const svc = data.service || {};
      autostartToggle.checked = !!svc.autostart;
      autostartLabel.textContent = svc.autostart ? "已开启" : "未开启";
      autostartBadge.textContent = svc.autostart ? "自启 ON" : "设置";
      autostartBadge.className = `badge ${svc.autostart ? "READY" : ""}`;
      const ver = svc.version ? `v${svc.version}` : "";
      const verEl = el("appVersion");
      if (verEl && ver) verEl.textContent = ver;
      el("serviceMeta").textContent = `${ver ? ver + " · " : ""}PID ${svc.pid || "-"} · 端口 ${svc.port || 18865} · 已运行 ${fmtDur(svc.uptime_sec || 0)}${svc.script_path ? " · " + svc.script_path : ""}`;

      const b = data.bridge || {};
      setHtmlIfChanged(bridgeCardEl, "bridge", JSON.stringify(b), () => b.connected
        ? `<div class="status-row"><span><span class="dot ok"></span> 执行 Agent 在线 ${b.online_agents ?? ""}/${b.total_agents ?? ""}</span><span class="badge READY">AUTO</span></div>
           <div class="cipher-box"><span>任务码</span><strong>${escapeHtml(b.cipher || "")}</strong></div>
           <div class="path-hint">${escapeHtml(b.path || "")}</div>`
        : `<div class="status-row"><span><span class="dot err"></span> 暂无在线执行 Agent</span></div><div class="cipher-box"><span>任务码</span><strong>${escapeHtml(b.cipher || "")}</strong></div><div class="path-hint">任务会排队，Agent 上线后自动投递</div>`);

      cachedDriverTypes = data.driver_types || [];
      fillAgentTypes();
      renderTasks(data.tasks || [], data.reviewing_count || 0);
      renderAgents(data.agents || [], !!b.connected);

      const workers = data.workers || [];
      el("workerCount").textContent = workers.length;
      const platItems = [{ value: "", label: "自动轮询（默认）" }].concat(
        workers.map((w) => ({ value: String(w.worker_id),
          label: `${w.browser} · ${String(w.platform).toUpperCase()} (${w.disabled ? "已停用" : workerStateText(w.status)})`,
          disabled: !!w.disabled }))
      );
      syncSelectOptions(platformEl, platItems);
      // 当前选中的节点被停用 → 自动切回自动轮询
      const cur = workers.find((w) => String(w.worker_id) === platformEl.value);
      if (cur && cur.disabled) platformEl.value = "";

      const wHash = JSON.stringify(workers.map((w) => [w.worker_id, w.browser, w.platform, w.status, w.disabled, w.conflict]));
      setHtmlIfChanged(workersEl, "workers", wHash, () => {
        if (!workers.length) return '<div class="muted-empty">暂无在线标签页（打开 AI 网页将自动接入）</div>';
        const conflictHtml = workers.some((w) => w.conflict)
          ? `<div class="worker-conflict">⚠ 检测到双扩展冲突：同一浏览器装了两个 WebAI Router 扩展，请停用其中一个。</div>` : "";
        return conflictHtml + workers.map((w) => `
        <div class="worker-item ${w.disabled ? "worker-disabled" : ""}">
          <div style="min-width:0">
            <div class="worker-name">${escapeHtml(String(w.platform).toUpperCase())}
              ${w.disabled ? '<span class="badge off">已停用</span>' : ""}</div>
            <div class="worker-meta" title="${escapeHtml(w.browser || "")}">${escapeHtml(w.browser || "")}</div>
          </div>
          <div style="display:flex;align-items:center;gap:6px;flex-shrink:0">
            <span class="badge ${escapeHtml(w.status)}" title="${escapeHtml(w.status)}">${escapeHtml(workerStateText(w.status))}</span>
            ${(w.status === "COOLDOWN" || w.status === "NEEDS_HUMAN") && !w.disabled ? `<button class="btn-xs" data-action="reset-worker" data-id="${escapeHtml(w.worker_id)}">恢复</button>` : ""}
            <label class="wx-toggle" title="${w.disabled ? "已停用，不参与轮询" : "启用中，参与自动轮询"}">
              <input type="checkbox" data-action="toggle-worker" data-id="${escapeHtml(w.worker_id)}" ${w.disabled ? "" : "checked"}>
              <span class="wx-slider"></span>
            </label>
          </div>
        </div>`).join("");
      });

      el("approvalCount").textContent = data.approvals.length;
      setHtmlIfChanged(approvalsEl, "approvals", JSON.stringify(data.approvals), () => data.approvals.length ? data.approvals.map((a) => `
        <div class="worker-item">
          <div><div class="worker-name" style="font-size:12px">${escapeHtml(a.title)}</div><div class="worker-meta">${escapeHtml(a.agent_name || "")}</div></div>
          <div style="display:flex;gap:4px;flex-shrink:0">
            <button class="btn-xs approve" data-action="approve" data-id="${escapeHtml(a.task_id || a.filename)}">批准</button>
            <button class="btn-xs reject" data-action="reject" data-id="${escapeHtml(a.task_id || a.filename)}">拒绝</button>
          </div>
        </div>`).join("") : '<div class="muted-empty">暂无待审批任务</div>');

      renderChat(data.messages || []);
      pruneLive();
    } catch (_) {}
  }

  document.addEventListener("change", async (e) => {
    const cb = e.target.closest('input[data-action="toggle-worker"]');
    if (!cb) return;
    const wid = cb.dataset.id;
    const disabled = !cb.checked;
    const res = await apiFetch("/api/worker/toggle", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ worker_id: wid, disabled })
    });
    const data = await res.json().catch(() => ({}));
    if (!data.ok) alert("切换失败：" + (data.error || "未知错误"));
    else if (data.note) console.info(data.note);
    refresh();
  });

  document.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-action]");
    if (!btn) return;
    const act = btn.dataset.action, id = btn.dataset.id;
    if (act === "open-task") openTaskModal(Number(btn.dataset.idx));
    else if (act === "copy-msg") {
      navigator.clipboard?.writeText(msgTextById.get(id) || "");
      const old = btn.textContent; btn.textContent = "✓ 已复制";
      setTimeout(() => { btn.textContent = old; }, 1400);
    } else if (act === "copy-code") {
      const code = btn.closest(".md-code-wrap, .wbr-viz-card")?.querySelector("pre")?.textContent || "";
      navigator.clipboard?.writeText(code);
      btn.textContent = "✓ 已复制";
      setTimeout(() => { btn.textContent = "复制代码"; }, 1400);
    } else if (act === "viz-toggle") {
      const card = btn.closest(".wbr-viz-card");
      if (card) {
        const showCode = card.dataset.vizMode !== "code";
        card.dataset.vizMode = showCode ? "code" : "preview";
        const prev = card.querySelector(".wbr-viz-preview");
        const pre = card.querySelector(".wbr-viz-code");
        if (prev) prev.style.display = showCode ? "none" : "";
        if (pre) pre.style.display = showCode ? "" : "none";
        btn.textContent = showCode ? "效果预览" : "查看源码";
      }
    } else if (act === "viz-popout") {
      openVizPopout(id);
    } else if (act === "zoom-img") {
      const src = btn.getAttribute("src");
      if (src) {
        const ov = document.createElement("div");
        ov.className = "wbr-lightbox";
        ov.innerHTML = `<img src="${escapeHtml(src)}" alt="预览">`;
        ov.onclick = () => ov.remove();
        document.body.appendChild(ov);
      }
    }
    else if (act === "focus-tab") await apiFetch("/api/tab/focus", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ worker_id: id }) });
    else if (act === "reset-worker") { await apiFetch("/api/worker/reset", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ worker_id: id }) }); refresh(); }
    else if (act === "test-agent-form") await runAgentTest(formBody(), btn);
    else if (act === "test-agent") await runAgentTest({ id }, btn);
    else if (act === "approve" || act === "reject") { await apiFetch("/api/approval", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ task_id: id, approve: act === "approve" }) }); refresh(); }
    else if (act === "cancel-task" || act === "retry-task") {
      if (act === "cancel-task" && !confirm("确认取消这个任务？")) return;
      await apiFetch(act === "cancel-task" ? "/api/task/cancel" : "/api/task/retry", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ task_id: id }) });
      modalBackdrop.classList.remove("open"); openTaskId = null; refresh();
    }
    else if (act === "edit-agent") editAgent(id);
    else if (act === "default-agent") {
      const a = cachedAgents.find((x) => x.id === id);
      if (a) { await apiFetch("/api/agents/save", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ ...a, is_default: true }) }); refresh(); }
    } else if (act === "delete-agent") {
      await apiFetch("/api/agents/delete", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ id }) }); refresh();
    }
  });

  async function send() {
    const text = inputEl.value.trim();
    if (!text) return;
    inputEl.value = "";
    inputEl.style.height = "auto";
    await apiFetch("/api/chat", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text, platform: platformEl.value, auto_bridge: autoBridgeEl.checked, agent_id: agentSelectEl.value })
    });
    refresh();
  }

  el("sendBtn").onclick = send;
  agentSelectEl.onchange = () => updateActiveAgentBadge(true);
  el("closeModal").onclick = () => { modalBackdrop.classList.remove("open"); openTaskId = null; };
  modalBackdrop.onclick = (e) => { if (e.target === modalBackdrop) { modalBackdrop.classList.remove("open"); openTaskId = null; } };
  el("openSettingsBtn").onclick = () => settingsBackdrop.classList.add("open");
  el("closeSettings").onclick = () => settingsBackdrop.classList.remove("open");
  settingsBackdrop.onclick = (e) => { if (e.target === settingsBackdrop) settingsBackdrop.classList.remove("open"); };

  el("newAgentType").onchange = syncAgentFormType;
  el("resetAgentFormBtn").onclick = resetAgentForm;
  el("addAgentBtn").onclick = async () => {
    const body = formBody();
    const type = body.type;
    if (!body.name) return alert("请填写 Agent 名称");
    if ((type === "watchpaths" || type === "file") && !body.target) return alert("请填写目录绝对路径");
    if (type === "cli" && !body.command) return alert("请填写命令模板");
    if (type === "ssh" && (!body.host || !body.command)) return alert("请填写 SSH 主机和远端命令");
    if (type === "hermes-api" && el("newAgentKeySource").value !== "local" && !body.base_url) return alert("请填写 Hermes 地址");
    body.role = body.role || "";          // 不预填任何能力定位
    const res = await apiFetch("/api/agents/save", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    if (!res.ok) return alert("保存失败");
    resetAgentForm();
    refresh();
  };

  el("testAgentBtn").onclick = () => runAgentTest(formBody(), el("testAgentBtn"));

  autostartToggle.onchange = async () => {
    const res = await apiFetch("/api/service/autostart", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ enabled: autostartToggle.checked }) });
    const data = await res.json();
    if (!data.ok) alert("设置失败：" + (data.message || ""));
    refresh();
  };

  el("restartSvcBtn").onclick = async () => {
    if (!confirm("确认重启本地 Router 服务？约 1 秒后自动恢复。")) return;
    await apiFetch("/api/service/restart", { method: "POST" }).catch(() => {});
    setTimeout(() => location.reload(), 1500);
  };
  el("stopSvcBtn").onclick = async () => {
    if (!confirm("确认停止本地 Router 服务？停止后此页面将断开连接。")) return;
    await apiFetch("/api/service/stop", { method: "POST" }).catch(() => {});
    alert("服务已停止。");
  };

  inputEl.addEventListener("input", () => { inputEl.style.height = "auto"; inputEl.style.height = Math.min(inputEl.scrollHeight, 160) + "px"; });
  inputEl.addEventListener("keydown", (e) => {
    if (e.isComposing || e.keyCode === 229) return;
    if (enterToSendEl.checked && e.key === "Enter" && !e.shiftKey && !e.metaKey && !e.ctrlKey) { e.preventDefault(); send(); }
    else if (!enterToSendEl.checked && (e.metaKey || e.ctrlKey) && e.key === "Enter") { e.preventDefault(); send(); }
  });

  refresh();
  connectEvents();
  setInterval(refresh, 4000);   // SSE 推送为主，轮询兜底
})();
