#!/usr/bin/env python3
"""协议桥业务逻辑模块：通用派单/审阅 Prompt、报告归一化、状态机读写与系统守护配置。"""
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

SENSITIVE_KEY_RE = re.compile(r"(password|passwd|secret|token|api_key|private_key|credential)", re.I)
TASK_STAGES = ("01_queued", "02_running", "03_awaiting_approval", "04_done", "05_failed")


def now_iso():
    """返回东八区/本地带时区偏移的 ISO8601 时间戳。"""
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def redact(obj):
    """递归脱敏字典和列表中的敏感字段值。"""
    if isinstance(obj, dict):
        return {k: ("***" if SENSITIVE_KEY_RE.search(str(k)) else redact(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact(x) for x in obj]
    return obj


def parse_ts(iso_str):
    """宽容解析带或不带冒号偏移的 ISO 时间戳为 Unix 秒。"""
    if not iso_str:
        return None
    try:
        s = str(iso_str).replace("Z", "+00:00")
        if len(s) >= 5 and s[-5] in "+-" and ":" not in s[-5:]:
            s = s[:-2] + ":" + s[-2:]
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


def _agent_roster_text(agents, selected):
    """把当前可用的执行 Agent 列给网页 AI，让它按能力选择执行者。"""
    rows = []
    for a in agents or []:
        if not a.get("enabled", True):
            continue
        caps = "、".join(a.get("capabilities") or []) or (a.get("role") or "全能执行")
        mark = "（默认）" if selected and a.get("id") == selected.get("id") else ""
        online = "" if a.get("_online", True) else "（当前离线，任务会排队）"
        rows.append(f"- `{a.get('id')}`{mark}：{a.get('name')} —— {caps}{online}")
    return "\n".join(rows)


def build_dispatch_prompt(user_text, agent, cipher, agents=None):
    """构造规划端 Prompt：列出可用执行 Agent，信封里可用 agent 字段指定执行者。"""
    agent_name = (agent or {}).get("name") or "本地执行 Agent"
    agent_role = (agent or {}).get("role") or "全能本地执行端"
    roster = _agent_roster_text(agents, agent)
    multi = bool(roster and roster.count("\n") >= 1)
    notes = "\n".join(f"- {a.get('name')}：{a.get('notes')}" for a in (agents if agents else ([agent] if agent else [])) if a and a.get("notes") and a.get("enabled", True))
    return (
        "【协同执行架构与自动派单协议（请严格遵守）】\n"
        f"你当前是本系统的【规划架构师 (Architect)】，后方已通过 Web AI Router 真实接入具备完整本机控制权的本地执行端，默认执行者：**{agent_name}**（定位：{agent_role}）。\n"
        + (f"当前可调度的执行 Agent：\n{roster}\n" if multi else "")
        + "凡是常规 AI 无法触及本机的事情，本地执行端全部都能代为真实落地执行——**只要是 AI 能做的，本地执行端都能做**：包括但不限于编写与重构代码、开发完整工程项目、运行构建与测试、本机任意文件与目录读写、Shell 命令执行、软件配置、浏览器与桌面操控、以及各类本地/内网设备运维。\n\n"
        "【规则区分】\n"
        "1. **纯对话场景**：若用户只是在闲聊、概念提问、探讨思路，或明确说只需文字方案/参考代码而不需要在真实环境中落地操作，请直接用自然语言回复，**严禁**输出下方任务码信封。\n"
        "2. **需要落地执行或采集真实状态场景**：凡涉及在用户本机、代码仓库、工程项目、文件系统、软件环境或远端设备中真实查看、创建、编程开发、修改、测试、部署或运维的任何请求：\n"
        "   - **严禁回复“我无法直接访问你的电脑/文件/终端，只能提供命令让你自己运行”**——你可以通过输出任务码把执行步骤交给本地执行端实际完成；\n"
        "   - 先用 1–3 句简明说明执行思路，并在最末尾用 **Markdown 代码块**输出任务码信封（必须放进 ```text 代码块内，防止网页端吞掉尖括号，且勿遗漏起止标记）：\n"
        "```text\n"
        f"<<<HERMES_EXEC:{cipher}>>>\n"
        '{"title":"简短中文标题","objective":"清晰可验收的目标",'
        + ('"agent":"执行 Agent 的 id（不写则用默认）",' if multi else "")
        + '"risk_level":"low","constraints":["严禁输出明文密码/Token/私钥"],"steps":[{"id":"s1","action":"具体可执行动作（尽量明确路径、参数或命令）","expected_output":"预期得到的详细结果"}],"rollback_plan":null}\n'
        "<<<END_HERMES_EXEC>>>\n"
        "```\n"
        + ("   - 若需要多个执行 Agent 分工，可以连续输出多个信封，每个信封各指定一个 agent；后一个信封可加 \"depends_on\":[\"前一个信封的 title\"] 表示需等前者完成。\n" if multi else "")
        + "\n【编写步骤重要规范】\n"
        "- 若为查询/巡检/盘点类任务，steps 中必须明确要求收集完整的关键明细字段（例如查 Docker 需包含容器名、镜像、状态/健康度、端口映射、CPU%、内存占用、异常或重启情况），避免笼统只查概要。\n"
        + (f"- 执行端环境参考（仅当用户提及对应名称时防误连）：\n{notes}\n" if notes else "")
        + "- JSON 规范：`risk_level` 只能为 `low` / `medium` / `high`；JSON 字符串内部禁止出现未转义双引号（命令参数请用单引号或中文描述）；严禁包含任何明文密码、Token 或私钥。\n\n"
        "用户消息：" + user_text
    )


def build_review_prompt(task_obj, report_obj, artifacts_text, agent_name):
    """构造方案 A 交付审阅 Prompt，让网页大脑输出和 Gemini App 一致的详实中文验收报告。"""
    norm = normalize_report(report_obj, task_obj)
    brief_task = {
        "task_id": (task_obj or {}).get("task_id", norm.get("task_id", "")),
        "title": (task_obj or {}).get("title", ""),
        "objective": (task_obj or {}).get("objective", ""),
        "constraints": (task_obj or {}).get("constraints", []),
        "steps": (task_obj or {}).get("steps", []),
    }
    art_section = f"\n\n### 关联附件原文\n{artifacts_text}" if artifacts_text else ""
    return (
        "【本地执行交付结果审阅任务（只做审阅与排版汇报，严禁再次派单）】\n"
        f"本地执行端 **{agent_name}** 已完成以下任务并回传结构化汇报。请你作为【规划与验收架构师】，严格核对任务目标、执行步骤与实际输出是否一致（如是否存在目标主机弄错、数据残缺、隐藏风险等），并用清晰、完整、面向用户直读的中文 Markdown 输出一份**正式验收报告**。\n\n"
        "【输出结构要求】\n"
        "1. **执行结论**：第一段直接给出明确结论（成功/存在偏差/部分完成）、核心量化指标，以及核对过程是否完全符合约束。\n"
        "2. **详细结果与核心数据表**：**严禁只写“OK”或泛泛概括**！若输出中包含多条记录（如容器、服务、文件、进程、测试结果、代码改动清单），**必须整理成对齐清晰的 Markdown 表格**，保留所有重要数据列（如名称、镜像/路径、状态/健康度、CPU/内存/端口、关键指标等）；保持分节紧凑清晰，避免无意义空行堆砌。\n"
        "3. **异常、风险与合规核查**：整合汇报中的 `issues`、`risks`、`constraints_respected` 以及你审阅发现的隐患；若无异常也请明确注明“无异常”。\n"
        "4. **下一步建议**：列出具体可执行的后续建议（只给建议供用户拍板）。\n"
        "5. **禁止输出任务码**：本回复仅用于审阅交付，**严禁**在末尾输出 `<<<HERMES_EXEC:...>>>` 任务码信封。\n\n"
        f"### 原始任务单\n```json\n{json.dumps(redact(brief_task), ensure_ascii=False, indent=2)}\n```\n\n"
        f"### 执行汇报单\n```json\n{json.dumps(redact(norm), ensure_ascii=False, indent=2)}\n```"
        f"{art_section}"
    )


def repair_inner_quotes(s):
    """修复 JSON 字符串值内部未转义的双引号。"""
    out, in_str, esc, n = [], False, False, len(s)
    for i, ch in enumerate(s):
        if esc:
            out.append(ch); esc = False; continue
        if ch == "\\" and in_str:
            out.append(ch); esc = True; continue
        if ch == '"':
            if not in_str:
                in_str = True; out.append(ch)
            else:
                j = i + 1
                while j < n and s[j] in " \t\r\n":
                    j += 1
                if j >= n or s[j] in ",}]:":
                    in_str = False; out.append(ch)
                else:
                    out.append('\\"')
        else:
            out.append(ch)
    return "".join(out)


def _parse_envelope_body(body):
    raw_str = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", body.strip())
    raw_str = re.sub(r"\s*```$", "", raw_str).strip()
    lb, rb = raw_str.find("{"), raw_str.rfind("}")
    if lb != -1 and rb != -1:
        raw_str = raw_str[lb:rb + 1]
    raw_str = raw_str.replace("\u201c", '"').replace("\u201d", '"').replace("\u2018", "'").replace("\u2019", "'")
    raw_str = re.sub(r",\s*([}\]])", r"\1", raw_str)
    raw, last_err = None, None
    for cand in (raw_str, repair_inner_quotes(raw_str)):
        try:
            raw = json.loads(cand, strict=False)
            break
        except Exception as e:
            last_err = e
    if raw is None:
        pos = getattr(last_err, "pos", 0)
        snip = raw_str[max(0, pos - 25):pos + 25].replace("\n", " ")
        return None, f"JSON 解析错误: {last_err} | 附近文本: {snip}"
    if not isinstance(raw, dict) or not raw.get("objective") or not isinstance(raw.get("steps"), list) or not raw["steps"]:
        return None, "缺少必填字段 objective 或非空 steps 数组"
    return raw, None


TRUNCATED_ENVELOPE_RE = re.compile(r"(?:<<<|===)?(?:END_)?HERMES_EXEC\b")


def envelope_pattern(cipher):
    c = re.escape(cipher)
    return re.compile(
        rf"(?:```[a-zA-Z0-9_-]*[ \t]*\r?\n)?"
        rf"(?:<<<|===)HERMES_EXEC:{c}(?:>>>|===)\s*([\s\S]*?)\s*(?:<<<|===)END_HERMES_EXEC(?:>>>|===)"
        rf"(?:[ \t]*\r?\n```)?"
    )


def parse_task_envelopes(text, cipher):
    """提取全部任务码信封，返回 (clean_display, [raw_dict...], [err...])。"""
    pat = envelope_pattern(cipher)
    bodies = pat.findall(text or "")
    if not bodies:
        if TRUNCATED_ENVELOPE_RE.search(text or ""):
            return text, [], ["检测到任务信封被截断或缺少起止标记（可能被网页渲染过滤或流式丢段），未触发派单"]
        return text, [], []
    clean_display = pat.sub("", text).strip()
    items, errs = [], []
    for b in bodies:
        raw, err = _parse_envelope_body(b)
        if raw is not None:
            items.append(raw)
        else:
            errs.append(err)
    return clean_display, items, errs


def parse_task_envelope(text, cipher):
    """兼容旧接口：只取第一个信封，返回 (clean_display, raw_dict, err_msg)。"""
    clean, items, errs = parse_task_envelopes(text, cipher)
    if not items and not errs:
        return text, None, None
    if items:
        return clean, items[0], None
    return clean, None, errs[0]


def next_task_id(target_dir=None, slug="webbrain", prefix="G", exists=None):
    """生成唯一任务号 <prefix>-YYYYMMDD-HHMMSS-<slug>，同秒碰撞自动追加 -2、-3。

    exists: 可选回调，判断某个 id 是否已被任务中心占用。
    """
    base = f"{prefix}-{time.strftime('%Y%m%d-%H%M%S')}-{slug}"
    existing = set()
    if target_dir:
        for st in TASK_STAGES:
            d = Path(target_dir) / "tasks" / st
            if d.exists():
                existing.update(p.stem for p in d.glob("*.json"))
    taken = lambda x: x in existing or bool(exists and exists(x))
    if not taken(base):
        return base
    seq = 2
    while taken(f"{base}-{seq}"):
        seq += 1
    return f"{base}-{seq}"


def normalize_report(raw_report, task_obj=None):
    """归一化历史 v1.0/v1.1 与新版 Web Brain 的多种汇报 JSON 变体字段。"""
    rep = redact(dict(raw_report or {}))
    raw_steps = rep.get("step_results")
    if not isinstance(raw_steps, list):
        raw_steps = rep.get("steps_executed") if isinstance(rep.get("steps_executed"), list) else []
    task_steps = {str(s.get("id")): s.get("action", "") for s in (task_obj or {}).get("steps", []) if isinstance(s, dict)}
    norm_steps = []
    for idx, s in enumerate(raw_steps, 1):
        if not isinstance(s, dict):
            continue
        sid = s.get("id") or s.get("step_id") or f"s{idx}"
        action = s.get("action") or task_steps.get(str(sid)) or f"步骤 {sid}"
        cmd = s.get("command") or s.get("command_or_tool") or ""
        out = s.get("result") or s.get("output") or s.get("output_summary") or s.get("detail") or ""
        ec = s.get("exit_code")
        ok = s.get("ok")
        if ok is None:
            ok = (ec == 0 or ec is None) and str(s.get("status", "")).lower() not in ("error", "failed")
        norm_steps.append({
            "id": sid, "action": action, "command": cmd,
            "result": out, "exit_code": ec, "ok": bool(ok),
            "status": s.get("status") or ("ok" if ok else "error")
        })
    rep["step_results"] = norm_steps
    for key in ("issues", "risks", "next_suggestions", "constraints_respected"):
        val = rep.get(key)
        if isinstance(val, str) and val.strip():
            rep[key] = [val.strip()]
        elif not isinstance(val, list):
            rep[key] = []
    if not rep.get("constraints_respected") and isinstance(rep.get("constraints_compliance"), dict):
        rep["constraints_respected"] = [f"{k}: {v}" for k, v in rep["constraints_compliance"].items()]
    return rep


def load_artifacts_text(bridge_dir, report_obj, max_chars=8000):
    """安全读取汇报关联的 artifacts/ 文本文件内容，防止路径穿越。"""
    if not bridge_dir:
        return ""
    art_root = (bridge_dir / "artifacts").resolve()
    refs = (report_obj or {}).get("artifacts") or []
    chunks, total = [], 0
    for item in refs:
        rel = item.get("path") or item.get("url") if isinstance(item, dict) else str(item or "")
        if not rel or rel.startswith(("http://", "https://")):
            continue
        p = Path(rel)
        cand = p.resolve() if p.is_absolute() else (bridge_dir / p).resolve()
        if not (str(cand).startswith(str(art_root) + "/") and cand.is_file() and cand.suffix.lower() in (".md", ".txt", ".log", ".json")):
            continue
        try:
            txt = cand.read_text(encoding="utf-8", errors="replace").strip()
            if not txt:
                continue
            remain = max_chars - total
            if remain <= 0:
                break
            snippet = txt[:remain] + ("\n...(已截断)" if len(txt) > remain else "")
            chunks.append(f"#### 附件 `{cand.name}`\n{snippet}")
            total += len(snippet)
        except Exception:
            pass
    return "\n\n".join(chunks)


def _format_pipe_rows(text):
    """将命令行输出中的 `||` / `|` 分隔记录转为规范 Markdown 表格。"""
    if not text:
        return ""
    lines = [seg.strip() for seg in text.replace(" || ", "\n").splitlines() if seg.strip()]
    pipe_rows = [[c.strip() for c in ln.split("|")] for ln in lines if "|" in ln]
    if len(pipe_rows) >= 1 and all(len(r) == len(pipe_rows[0]) and len(r) >= 2 for r in pipe_rows):
        cols = len(pipe_rows[0])
        header = "| " + " | ".join(f"字段 {i + 1}" for i in range(cols)) + " |"
        sep = "| " + " | ".join("---" for _ in range(cols)) + " |"
        body = "\n".join("| " + " | ".join(c.replace("|", "\\|") for c in r) + " |" for r in pipe_rows)
        non_pipe = "\n".join(ln for ln in lines if "|" not in ln)
        tbl = f"{header}\n{sep}\n{body}"
        return f"{non_pipe}\n\n{tbl}".strip() if non_pipe else tbl
    return "\n".join(lines)


def render_fallback_markdown(norm_report, task_obj=None, artifacts_text=""):
    """当网页 AI 不可用时，生成完整详实、带表格的中文降级验收报告。"""
    status_map = {"success": "✅ 执行成功", "partial": "⚠️ 部分完成", "failed": "❌ 执行失败", "awaiting_approval": "🛑 高危待批"}
    st_txt = status_map.get(norm_report.get("status", ""), norm_report.get("status", "已汇报"))
    title = (task_obj or {}).get("title") or norm_report.get("task_id") or "任务汇报"
    parts = [f"## {title}（{st_txt}）\n"]
    if norm_report.get("summary"):
        parts.append(f"**执行结论**：{norm_report['summary']}\n")
    if norm_report.get("step_results"):
        parts.append("### 执行步骤与采集明细\n")
        for idx, s in enumerate(norm_report["step_results"], 1):
            badge = "OK" if s.get("ok") else f"EXIT {s.get('exit_code')}"
            parts.append(f"**{idx}. {s.get('action')}** (`{badge}`)")
            if s.get("command"):
                parts.append(f"- 执行命令：`{s['command']}`")
            if s.get("result"):
                formatted = _format_pipe_rows(str(s["result"]))
                parts.append(f"\n{formatted}\n")
    if norm_report.get("evidence"):
        parts.append("### 关键结构化证据\n```json\n" + json.dumps(norm_report["evidence"], ensure_ascii=False, indent=2) + "\n```\n")
    if artifacts_text:
        parts.append(f"### 关联交付附件\n{artifacts_text}\n")
    if norm_report.get("issues") or norm_report.get("risks"):
        parts.append("### 异常与风险关注")
        for x in norm_report.get("issues", []):
            parts.append(f"- ⚠️ {x}")
        for x in norm_report.get("risks", []):
            parts.append(f"- 🔶 {x}")
    if norm_report.get("constraints_respected"):
        parts.append("\n### 安全约束核验")
        for x in norm_report["constraints_respected"]:
            parts.append(f"- ✓ {x}")
    if norm_report.get("next_suggestions"):
        parts.append("\n### 下一步建议")
        for x in norm_report["next_suggestions"]:
            parts.append(f"- {x}")
    return "\n".join(parts).strip()


def find_task_doc(bridge_dir, tid):
    """在五个状态目录中查找任务单并脱敏返回。"""
    if not bridge_dir:
        return None
    for folder in ("04_done", "05_failed", "03_awaiting_approval", "02_running", "01_queued"):
        tf = bridge_dir / "tasks" / folder / f"{tid}.json"
        if tf.exists():
            try:
                return redact(json.loads(tf.read_text(encoding="utf-8")))
            except Exception:
                pass
    return None


def scan_tasks(bridge_dir):
    """扫描协议桥五个状态目录并关联归一化后的报告。"""
    if not bridge_dir:
        return []
    stages = [("02_running", "running"), ("01_queued", "queued"), ("03_awaiting_approval", "awaiting_approval"), ("04_done", "done"), ("05_failed", "failed")]
    rep_dir = bridge_dir / "reports"
    items = []
    for folder, stage in stages:
        d = bridge_dir / "tasks" / folder
        if not d.exists():
            continue
        for p in d.glob("*.json"):
            if p.name.startswith("."):
                continue
            try:
                j = redact(json.loads(p.read_text(encoding="utf-8")))
                tid = j.get("task_id", p.stem)
                rep_file = rep_dir / f"R-{tid}.json"
                rep = None
                if rep_file.exists():
                    try:
                        rep = normalize_report(json.loads(rep_file.read_text(encoding="utf-8")), j)
                    except Exception:
                        pass
                created_at = j.get("created_at", "")
                finished_at = (rep or {}).get("finished_at") or (
                    time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(p.stat().st_mtime)) if stage in ("done", "failed") else ""
                )
                t_start = parse_ts(created_at)
                t_end = parse_ts(finished_at) if finished_at else (time.time() if stage in ("queued", "running") else None)
                items.append({
                    "task_id": tid, "title": j.get("title", p.stem),
                    "agent_name": j.get("target_agent_name") or j.get("to") or "Hermes Agent",
                    "objective": j.get("objective", ""), "risk_level": j.get("risk_level", ""),
                    "stage": stage, "created_at": created_at, "finished_at": finished_at,
                    "duration_sec": max(0, int(t_end - t_start)) if (t_start and t_end) else None,
                    "mtime": p.stat().st_mtime, "steps": j.get("steps", []), "report": rep
                })
            except Exception:
                pass
    priority = {"running": 0, "queued": 1, "awaiting_approval": 2, "done": 3, "failed": 4}
    items.sort(key=lambda x: (priority.get(x["stage"], 9), -x["mtime"]))
    return items[:25]


def list_approvals(bridge_dir):
    """列出 03_awaiting_approval 目录下待人工审批的高危任务。"""
    if not bridge_dir:
        return []
    d = bridge_dir / "tasks" / "03_awaiting_approval"
    if not d.exists():
        return []
    out = []
    for p in sorted(d.glob("*.json")):
        try:
            j = json.loads(p.read_text(encoding="utf-8"))
            out.append({"filename": p.name, "title": j.get("title", p.name)})
        except Exception:
            pass
    return out


def decide_approval(bridge_dir, fname, approve):
    """审批高危任务：批准则置 auto_approve=True 并原子移入 01_queued，拒绝移入 05_failed。"""
    if not bridge_dir:
        return False, ""
    src = bridge_dir / "tasks" / "03_awaiting_approval" / Path(fname).name
    if not src.exists():
        return False, ""
    if approve:
        j = json.loads(src.read_text(encoding="utf-8"))
        j["auto_approve"] = True
        dst = bridge_dir / "tasks" / "01_queued"
        dst.mkdir(parents=True, exist_ok=True)
        tmp = dst / f".tmp_{src.name}"
        tmp.write_text(json.dumps(j, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(dst / src.name)
        src.unlink(missing_ok=True)
        return True, f"✅ 已批准：{j.get('task_id')}"
    dst = bridge_dir / "tasks" / "05_failed"
    dst.mkdir(parents=True, exist_ok=True)
    src.replace(dst / src.name)
    return True, f"❌ 已拒绝：{fname}"


def plist_path():
    """返回 macOS 开机自启 LaunchAgent plist 路径。"""
    return Path.home() / "Library" / "LaunchAgents" / "com.webai.router.plist"


def set_launchd_autostart(enabled, script_path, port, bridge_dir, data_dir):
    """创建或卸载 macOS LaunchAgent 常驻守护配置。"""
    plist = plist_path()
    try:
        if enabled:
            plist.parent.mkdir(parents=True, exist_ok=True)
            log_path = str(Path(data_dir) / "router.log")
            args = [sys.executable, str(Path(script_path).resolve()), "--port", str(port), "--data-dir", str(data_dir)]
            if bridge_dir:
                args += ["--bridge-dir", str(bridge_dir)]
            args_xml = "\n".join(f"    <string>{xml_escape(a)}</string>" for a in args)
            xml = (
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
                '<plist version="1.0"><dict>\n'
                '  <key>Label</key><string>com.webai.router</string>\n'
                f'  <key>ProgramArguments</key><array>\n{args_xml}\n  </array>\n'
                '  <key>RunAtLoad</key><true/>\n  <key>KeepAlive</key><true/>\n'
                f'  <key>StandardOutPath</key><string>{xml_escape(log_path)}</string>\n'
                f'  <key>StandardErrorPath</key><string>{xml_escape(log_path)}</string>\n'
                '</dict></plist>\n'
            )
            plist.write_text(xml, encoding="utf-8")
            subprocess.run(["launchctl", "unload", str(plist)], capture_output=True)
            subprocess.run(["launchctl", "load", str(plist)], capture_output=True)
            return True, "已开启开机自启动与后台守护"
        if plist.exists():
            subprocess.run(["launchctl", "unload", str(plist)], capture_output=True)
            plist.unlink(missing_ok=True)
        return True, "已关闭开机自启动"
    except Exception as e:
        return False, str(e)


AGENT_FIELDS = ("id", "name", "role", "type", "target", "host", "command", "cwd", "timeout_sec", "concurrency",
                "capabilities", "notes", "ssh_options", "enabled", "is_default",
                "profile", "model", "reasoning", "approval", "base_url", "api_key", "api_key_source", "dsh_bin")
def default_agents(default_bridge_dir):
    """开源默认执行 Agent（不含任何个人设备名 / 内网地址 / 预填能力标签）：

    - Hermes（hermes-api）：本机或远程 Hermes API Server。默认指向本机 127.0.0.1，
      连远端时由用户自行填 host:port 与 API Key（或切到「自动获取本机 ~/.hermes/.env」）。
    - DeepSeek Harness（dsh）：本机 /Applications/DeepSeek Harness.app，经 ACP 派单。
    - Hermes（WatchPaths）：保留但默认停用，目录指向本仓库自带的 bridge/。

    capabilities / notes 一律留空：能力由使用者按自己环境填写，不预置任何假设。
    """
    root = Path(__file__).resolve().parent.parent
    return [
        {"id": "hermes-api", "name": "Hermes", "role": "",
         "type": "hermes-api", "base_url": "http://127.0.0.1:8642", "api_key": "", "api_key_source": "manual",
         "capabilities": [], "notes": "", "enabled": True, "is_default": True},
        {"id": "dsh", "name": "DeepSeek Harness", "role": "",
         "type": "dsh", "profile": "wbr", "cwd": str(root / "workspace"), "approval": "auto", "concurrency": 2,
         "capabilities": [], "notes": "", "enabled": True, "is_default": False},
        {"id": "hermes-watchpaths", "name": "Hermes（WatchPaths）", "role": "",
         "type": "watchpaths", "target": str(default_bridge_dir or (root / "bridge")),
         "capabilities": [], "notes": "", "enabled": False, "is_default": False},
    ]


def normalize_agent(a):
    a = dict(a)
    if a.get("type") in (None, "", "file_bridge"):
        a["type"] = "watchpaths"
    caps = a.get("capabilities")
    if isinstance(caps, str):
        a["capabilities"] = [c.strip() for c in re.split(r"[,，、]", caps) if c.strip()]
    elif not isinstance(caps, list):
        a["capabilities"] = []
    a.setdefault("enabled", True)
    a.setdefault("is_default", False)
    return a


def load_agents(agents_file, default_bridge_dir):
    """读取 Agent 注册表（自动迁移旧 file_bridge 类型）；为空则初始化默认 Hermes（WatchPaths）。"""
    if agents_file.exists():
        try:
            data = json.loads(agents_file.read_text(encoding="utf-8"))
            if isinstance(data, list) and data:
                return [normalize_agent(a) for a in data]
        except Exception:
            pass
    default = default_agents(default_bridge_dir)
    save_agents(agents_file, default)
    return default


def save_agents(agents_file, agents):
    """原子保存本地 Agent 注册表。"""
    agents_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = agents_file.with_name(".tmp_agents.json")
    tmp.write_text(json.dumps(agents, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except Exception:
        pass
    tmp.replace(agents_file)


def pick_agent(agents, default_bridge_dir, agent_id=None):
    """按指定 ID -> 默认 -> 首个启用项选择本地执行 Agent。"""
    for pred in (
        lambda a: agent_id and a.get("id") == agent_id and a.get("enabled", True),
        lambda a: agent_id and a.get("name") == agent_id and a.get("enabled", True),
        lambda a: a.get("is_default") and a.get("enabled", True),
        lambda a: a.get("enabled", True),
    ):
        for a in agents:
            if pred(a):
                return a
    return default_agents(default_bridge_dir)[0]


def upsert_agent(agents_file, agents, item):
    """新增或更新单个 Agent 配置并持久化（保留未提交的已有字段）。"""
    import secrets as _sec
    aid = (item.get("id") or "").strip() or f"agent-{_sec.token_hex(3)}"
    prev = next((a for a in agents if a.get("id") == aid), {})
    entry = dict(prev)
    for k in AGENT_FIELDS:
        if k in item:
            v = item[k]
            entry[k] = v.strip() if isinstance(v, str) else v
    entry["id"] = aid
    entry["name"] = entry.get("name") or "未命名 Agent"
    entry = normalize_agent(entry)
    updated = [dict(a) for a in agents]
    if entry.get("is_default"):
        for a in updated:
            a["is_default"] = False
    for i, a in enumerate(updated):
        if a.get("id") == aid:
            updated[i] = entry
            break
    else:
        updated.append(entry)
    if not any(a.get("is_default") for a in updated) and updated:
        updated[0]["is_default"] = True
    save_agents(agents_file, updated)
    return updated
